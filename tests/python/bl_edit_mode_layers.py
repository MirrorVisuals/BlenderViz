# SPDX-FileCopyrightText: 2026 Blender Authors
#
# SPDX-License-Identifier: Apache-2.0

# Edit Mode levels (modifier and node): weights, vertex groups, colors, UV maps and other attributes changed
# in a level are kept. Also: Inset and Subdivide on non-manifold meshes (they crashed).
# ./blender.bin --background --factory-startup --python tests/python/bl_edit_mode_layers.py
import os
import random
import sys
import tempfile

import bmesh
import bpy
from mathutils import Vector

failures = []
last_error = ""
KINDS = ("modifier", "node")
TMP = tempfile.mkdtemp(prefix="edit_mode_layers_")
SELECTION = "Edit Mode Selection"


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


def cube(name="Cube"):
    bpy.ops.mesh.primitive_cube_add()
    bpy.context.object.name = name
    return bpy.context.object


def edit(ob, fn):
    bm = bmesh.from_edit_mesh(ob.data)
    fn(bm)
    bmesh.update_edit_mesh(ob.data)


def evaluated(ob):
    bpy.context.view_layer.update()
    dg = bpy.context.evaluated_depsgraph_get()
    dg.update()
    return ob.evaluated_get(dg).data


def shown(ob):
    """The mesh being edited."""
    ob.update_from_editmode()
    # The data itself has no attribute values in Edit Mode.
    return ob.data.copy()


def co(v):
    return tuple(round(c, 3) + 0.0 for c in v.co)


def weights(ob, me):
    """Weights by position, with the names of the groups."""
    names = [g.name for g in ob.vertex_groups]
    return {co(v): sorted((names[g.group], round(g.weight, 3)) for g in v.groups
                          if g.group < len(names) and names[g.group] != SELECTION) for v in me.vertices}


def plain(value):
    if hasattr(value, "__len__"):
        return tuple(plain(x) for x in value)
    return round(value, 3) if isinstance(value, float) else value


def values(me, name):
    """Values of an attribute, by the position of the elements."""
    a = me.attributes.get(name)
    if a is None:
        return None
    pos = [co(v) for v in me.vertices]
    if a.domain == 'POINT':
        keys = pos
    elif a.domain == 'EDGE':
        keys = [tuple(sorted(pos[i] for i in e.vertices)) for e in me.edges]
    elif a.domain == 'FACE':
        keys = [tuple(sorted(pos[i] for i in p.vertices)) for p in me.polygons]
    else:
        keys = [None] * len(me.loops)
        for p in me.polygons:
            face = tuple(sorted(pos[i] for i in p.vertices))
            for i in p.loop_indices:
                keys[i] = (face, pos[me.loops[i].vertex_index])
    result = {}
    for key, item in zip(keys, a.data):
        field = next(f for f in ("color", "vector", "value") if hasattr(item, f))
        result.setdefault(key, []).append(plain(getattr(item, field)))
    return {k: sorted(v) for k, v in result.items()}


def select_top(ob):
    bpy.context.tool_settings.mesh_select_mode = (False, False, True)

    def fn(bm):
        for f in bm.faces:
            f.select_set(f.calc_center_median().z > max(v.co.z for v in bm.verts) - 1e-3)
    edit(ob, fn)


def extrude(z=1.0):
    bpy.ops.mesh.extrude_region_move(TRANSFORM_OT_translate={"value": (0, 0, z)})


def warning(ob):
    """The message of the level about paused edits (only the modifier shows it here)."""
    level = ob.modifiers["Level"]
    dg = bpy.context.evaluated_depsgraph_get()
    dg.update()
    return getattr(ob.evaluated_get(dg).modifiers[level.name], "error_message", "") or ""


def two_groups(ob):
    a, b = ob.vertex_groups.new(name="A"), ob.vertex_groups.new(name="B")
    for v in ob.data.vertices:
        a.add([v.index], 1.0 if v.co.z > 0 else 0.25, 'REPLACE')
        if v.co.x > 0:
            b.add([v.index], 0.5, 'REPLACE')


def difference(got, want):
    if isinstance(got, dict) and isinstance(want, dict):
        return [(k, got.get(k), want.get(k)) for k in {**got, **want} if got.get(k) != want.get(k)][:3]
    if isinstance(got, tuple) and len(got) == len(want):
        return [difference(a, b) for a, b in zip(got, want) if a != b]
    return got, want


def leave(ob, msg, read):
    """Tab out: `read(mesh)` is the same as while editing."""
    want = read(shown(ob))
    tab()
    got = read(evaluated(ob))
    check(ob.mode == 'OBJECT' and got == want, msg, last_error or difference(got, want))


def reopen_unchanged(ob, msg, read):
    before = read(evaluated(ob))
    tab()
    check(ob.mode == 'EDIT', msg + ": opens again", last_error)
    tab()
    check(read(evaluated(ob)) == before, msg + ": nothing changes when opened again")


def test_weights(kind):
    ob = cube()
    two_groups(ob)
    base = weights(ob, ob.data)
    add_level(ob, kind)

    def read(me):
        return weights(ob, me)
    tab()
    select_top(ob)
    ob.vertex_groups.active_index = 1
    bpy.context.scene.tool_settings.vertex_group_weight = 0.9
    bpy.ops.object.vertex_group_assign()
    leave(ob, "changed weights are kept", read)
    reopen_unchanged(ob, "changed weights", read)
    tab()
    select_top(ob)
    ob.vertex_groups.active_index = 0
    bpy.ops.object.vertex_group_remove_from()
    leave(ob, "vertices taken out of a group stay out", read)
    tab()
    select_top(ob)
    extrude()
    leave(ob, "extruded geometry", read)
    tab()
    bpy.ops.mesh.select_all(action='SELECT')
    bpy.ops.mesh.subdivide(number_cuts=1)
    leave(ob, "subdivided vertices get the mixed weights", read)
    reopen_unchanged(ob, "subdivided", read)
    check(weights(ob, ob.data) == base, "the mesh of the object keeps its weights")


def test_groups(kind):
    ob = cube()
    two_groups(ob)
    base = weights(ob, ob.data)
    add_level(ob, kind)
    displace = ob.modifiers.new("Displace", 'DISPLACE')
    displace.mid_level = 0.0
    ob.modifiers.active = ob.modifiers["Level"]
    displace.show_viewport = False

    def read(me):
        return weights(ob, me)
    tab()
    select_top(ob)
    bpy.ops.object.vertex_group_assign_new()
    ob.vertex_groups[-1].name = "New"
    want = read(shown(ob))
    tab()
    check("New" in ob.vertex_groups, "a new group is in the list of the object", ob.vertex_groups.keys())
    check(read(evaluated(ob)) == want, "a new group keeps its weights", read(evaluated(ob)))
    check(weights(ob, ob.data) == base, "without weights in the object's own mesh")
    displace.vertex_group = "New"
    displace.show_viewport = True
    height = max(v.co.z for v in evaluated(ob).vertices)
    check(height > 1.5, "a modifier above uses the new group", height)
    displace.show_viewport = False
    reopen_unchanged(ob, "new group", read)

    tab()
    ob.vertex_groups.active_index = ob.vertex_groups.find("New")
    bpy.ops.object.vertex_group_remove()
    leave(ob, "a group of the level removed again", read)
    check("New" not in ob.vertex_groups, "it leaves the list of the object", ob.vertex_groups.keys())

    tab()
    ob.vertex_groups.active_index = ob.vertex_groups.find("A")
    bpy.ops.object.vertex_group_remove()
    tab()
    names = {n for groups in weights(ob, evaluated(ob)).values() for n, _ in groups}
    check(names == {"B"}, "a group of the object removed in the level has no weights", names)
    check("A" in ob.vertex_groups and weights(ob, ob.data) == base, "the object keeps it")
    reopen_unchanged(ob, "removed group", read)
    ob.modifiers["Level"].show_viewport = False
    check(weights(ob, evaluated(ob)) == base, "it is back when the level is hidden")


def test_group_deleted_in_the_object(kind):
    ob = cube()
    add_level(ob, kind)
    tab()
    select_top(ob)
    bpy.ops.object.vertex_group_assign_new()
    name = ob.vertex_groups[-1].name
    tab()
    ob.vertex_groups.remove(ob.vertex_groups[name])
    check(name not in evaluated(ob).attributes, "the level does not bring it back")


def test_colors(kind):
    for domain in ('POINT', 'CORNER'):
        for data_type in ('FLOAT_COLOR', 'BYTE_COLOR'):
            reset()
            tag = "{} {}".format(domain, data_type)
            ob = cube()
            col = ob.data.color_attributes.new("Col", data_type, domain)
            for item in col.data:
                item.color = (1, 0, 0, 1)
            add_level(ob, kind)

            def paint(bm, color, name="Col"):
                seq = bm.verts if domain == 'POINT' else bm.loops
                layers = seq.layers.float_color if data_type == 'FLOAT_COLOR' else seq.layers.color
                items = bm.verts if domain == 'POINT' else [x for f in bm.faces for x in f.loops]
                for i, item in enumerate(items):
                    if i % 3:
                        item[layers[name]] = color
            tab()
            edit(ob, lambda bm: paint(bm, (0, 1, 0, 1)))
            leave(ob, tag + ": changed colors are kept", lambda me: values(me, "Col"))
            tab()
            select_top(ob)
            extrude()
            edit(ob, lambda bm: paint(bm, (0, 0, 1, 1)))
            leave(ob, tag + ": also on new geometry", lambda me: values(me, "Col"))
            tab()
            bpy.ops.geometry.color_attribute_add(name="New", domain=domain, data_type=data_type, color=(0, 1, 1, 1))
            edit(ob, lambda bm: paint(bm, (1, 1, 0, 1), "New"))
            leave(ob, tag + ": a new color attribute", lambda me: (values(me, "New"), values(me, "Col")))
            check(values(evaluated(ob), "New") is not None, tag + ": is there")
            check("New" not in ob.data.attributes, tag + ": not in the object's own mesh")
            reopen_unchanged(ob, tag, lambda me: (values(me, "New"), values(me, "Col")))
            tab()
            ob.data.color_attributes.active_color_index = ob.data.color_attributes.find("Col")
            bpy.ops.geometry.color_attribute_remove()
            tab()
            check(values(evaluated(ob), "Col") is None and values(evaluated(ob), "New") is not None,
                  tag + ": a removed color attribute", evaluated(ob).attributes.keys())
            check(plain(ob.data.color_attributes["Col"].data[1].color) == (1, 0, 0, 1),
                  tag + ": the object keeps it")


def test_first_color_is_active(kind):
    ob = cube()
    add_level(ob, kind)
    tab()
    bpy.ops.geometry.color_attribute_add(name="New", domain='CORNER', data_type='BYTE_COLOR', color=(0, 1, 1, 1))
    tab()
    active = evaluated(ob).color_attributes.active_color
    check(active is not None and active.name == "New", "the first color attribute is shown", active)


def test_attributes(kind):
    """Every type and domain, changed and added in the level."""
    types = {'FLOAT': (1.5, -2.0), 'INT': (3, -70000), 'BOOLEAN': (False, True), 'FLOAT_VECTOR': ((1, 2, 3), (4, 5, 6)),
             'FLOAT2': ((1, 2), (3, 4)), 'INT8': (3, -5), 'INT32_2D': ((1, 2), (3, 4)),
             'QUATERNION': ((1, 0, 0, 0), (0, 1, 0, 0)),
             'FLOAT4X4': tuple(tuple(tuple(k * (4 * row + col) for col in range(4)) for row in range(4))
                               for k in (1, -1))}
    for data_type, (first, second) in types.items():
        for domain in ('POINT', 'EDGE', 'FACE', 'CORNER'):
            reset()

            def write(mesh, name, value, step=1):
                a = mesh.attributes.get(name) or mesh.attributes.new(name, data_type, domain)
                field = "vector" if hasattr(a.data[0], "vector") else "value"
                for item in list(a.data)[::step]:
                    setattr(item, field, value)
            ob = cube()
            write(ob.data, "val", first)
            add_level(ob, kind)
            tab()
            # Written like Weight Paint and other modes do: in the mesh of the session.
            bpy.ops.object.mode_set(mode='OBJECT')
            write(ob.data, "val", second, 3)
            write(ob.data, "new", first)
            write(ob.data, "new", second, 2)
            bpy.ops.object.mode_set(mode='EDIT')
            want = (values_raw(shown(ob), "val"), values_raw(shown(ob), "new"))
            tab()
            got = (values_raw(evaluated(ob), "val"), values_raw(evaluated(ob), "new"))
            check(ob.mode == 'OBJECT' and got == want and None not in want, "{} {}".format(data_type, domain),
                  last_error or (got, want))


def values_raw(me, name):
    a = me.attributes.get(name)
    if a is None:
        return None
    return [plain(getattr(item, "vector" if hasattr(item, "vector") else "value")) for item in a.data]


def uv_maps(me):
    """Every UV map, which one is active and which one is rendered."""
    return ({uv.name: values(me, uv.name) for uv in me.uv_layers},
            me.uv_layers.active.name if me.uv_layers.active else None,
            [uv.name for uv in me.uv_layers if uv.active_render])


def move_uvs(ob, offset, name="UVMap", only_selected=True):
    def fn(bm):
        layer = bm.loops.layers.uv[name]
        for f in bm.faces:
            if f.select or not only_selected:
                for i, x in enumerate(f.loops):
                    x[layer].uv.x += offset * (1 + i)
    edit(ob, fn)


def pins(me, name="UVMap"):
    a = me.attributes.get(".pn." + name)
    return sum(item.value for item in a.data) if a else 0


def test_uv_maps(kind):
    ob = cube()
    own = uv_maps(ob.data)
    level = add_level(ob, kind)
    tab()
    select_top(ob)
    move_uvs(ob, 0.1)
    leave(ob, "moved UVs are kept", uv_maps)
    check(uv_maps(evaluated(ob)) != own and uv_maps(ob.data) == own, "in the level, not in the object's own mesh")
    if kind == "modifier":
        check(level.attribute_edits_num == 4, "only the changed corners are stored", level.attribute_edits_num)
    tab()
    select_top(ob)
    bpy.ops.mesh.inset(thickness=0.2)
    extrude()
    move_uvs(ob, 0.05)
    leave(ob, "UVs of new faces", uv_maps)
    tab()
    bpy.ops.mesh.select_all(action='SELECT')
    bpy.ops.uv.smart_project()
    leave(ob, "unwrapped in the level", uv_maps)
    reopen_unchanged(ob, "UVs", uv_maps)

    tab()
    bpy.ops.mesh.select_all(action='SELECT')
    bpy.ops.mesh.uv_texture_add()
    new = ob.data.uv_layers.active.name
    move_uvs(ob, 0.3, new)
    ob.data.uv_layers[new].active_render = True
    leave(ob, "a new UV map, active and rendered", uv_maps)
    check(uv_maps(evaluated(ob))[1:] == (new, [new]), "it is the one used", uv_maps(evaluated(ob))[1:])
    reopen_unchanged(ob, "two UV maps", uv_maps)
    tab()
    ob.data.uv_layers["UVMap"].active_render = True
    ob.data.uv_layers.active = ob.data.uv_layers["UVMap"]
    leave(ob, "the first one is used again", uv_maps)
    tab()
    ob.data.uv_layers[new].name = "Light"
    leave(ob, "a renamed UV map", uv_maps)
    tab()
    ob.data.uv_layers.active = ob.data.uv_layers["UVMap"]
    bpy.ops.mesh.uv_texture_remove()
    leave(ob, "a removed UV map", uv_maps)
    check(list(uv_maps(evaluated(ob))[0]) == ["Light"], "only the other one is left")
    check(uv_maps(evaluated(ob))[1:] == ("Light", ["Light"]), "which is used now", uv_maps(evaluated(ob))[1:])
    check(uv_maps(ob.data) == own, "the object keeps its own")


def test_first_uv_map(kind):
    ob = cube()
    while ob.data.uv_layers:
        ob.data.uv_layers.remove(ob.data.uv_layers[0])
    add_level(ob, kind)
    tab()
    bpy.ops.mesh.select_all(action='SELECT')
    bpy.ops.uv.smart_project()
    leave(ob, "unwrapped without a UV map before", uv_maps)
    maps, active, rendered = uv_maps(evaluated(ob))
    check(len(maps) == 1 and active in maps and rendered == [active], "the first UV map is used", (active, rendered))


def test_uv_pins(kind):
    ob = cube()
    add_level(ob, kind)
    tab()
    select_top(ob)

    def pin(bm):
        layer = bm.loops.layers.uv.verify()
        for f in bm.faces:
            if f.select:
                for x in f.loops:
                    x[layer].pin_uv = True
    edit(ob, pin)
    tab()
    tab()
    check(pins(shown(ob)) == 4, "pinned UVs are still pinned when opened again", pins(shown(ob)))
    tab()


def test_uvs_and_the_mesh_below(kind):
    ob = cube()
    sub = ob.modifiers.new("Subsurf", 'SUBSURF')
    sub.subdivision_type = 'SIMPLE'
    sub.levels = 2
    add_level(ob, kind)
    tab()
    select_top(ob)
    move_uvs(ob, 0.1)
    leave(ob, "edited above Subdivision", uv_maps)
    want = values(evaluated(ob), "UVMap")
    sub.levels = 1
    evaluated(ob)
    sub.levels = 2
    check(values(evaluated(ob), "UVMap") == want, "the same after lowering and raising it")
    # The other UVs still come from below.
    for item in ob.data.uv_layers["UVMap"].uv:
        item.vector.y += 2.0
    ob.data.update()
    got = values(evaluated(ob), "UVMap")
    top = max(v.co.z for v in evaluated(ob).vertices)
    is_top = {k: all(abs(p[2] - top) < 1e-3 for p in k[0]) for k in want}
    check(all(got[k] == want[k] for k in want if is_top[k]), "edited UVs stay when the ones below change")
    check(all(abs(got[k][0][1] - want[k][0][1] - 2.0) < 0.002 for k in want if not is_top[k]),
          "the others follow the mesh below")


def test_uvs_in_stack_and_files(kind):
    ob = cube()
    add_level(ob, kind)
    tab()
    select_top(ob)
    extrude()
    move_uvs(ob, 0.1)
    leave(ob, "first level", uv_maps)
    second = add_level(ob, kind)
    second.name = "Second"
    tab()
    select_top(ob)
    bpy.ops.mesh.uv_texture_add()
    move_uvs(ob, 0.2, ob.data.uv_layers.active.name, False)
    leave(ob, "second level", uv_maps)
    want = uv_maps(evaluated(ob))
    path = os.path.join(TMP, kind + "_uv.blend")
    bpy.ops.wm.save_as_mainfile(filepath=path)
    bpy.ops.wm.open_mainfile(filepath=path)
    ob = bpy.data.objects["Cube"]
    activate(ob)
    check(uv_maps(evaluated(ob)) == want, "saved and reopened")
    for name in ("Level", "Second"):
        bpy.ops.object.modifier_apply(modifier=name)
    check(uv_maps(ob.data)[0] == want[0], "applied")


def test_custom_normals(kind):
    ob = cube()
    add_level(ob, kind)
    tab()
    bpy.ops.object.mode_set(mode='OBJECT')
    ob.data.normals_split_custom_set([(0, 0.6, 0.8)] * len(ob.data.loops))
    bpy.ops.object.mode_set(mode='EDIT')
    tab()
    normals = {plain(tuple(n.vector)) for n in evaluated(ob).corner_normals}
    ok = all(abs(a - b) < 0.01 for n in normals for a, b in zip(n, (0, 0.6, 0.8)))
    check(ok, "custom normals are kept", normals)


def corner_normals(me):
    """Normals by the position of the face and the corner."""
    pos = [co(v) for v in me.vertices]
    result = {}
    for p in me.polygons:
        face = tuple(sorted(pos[i] for i in p.vertices))
        for i in p.loop_indices:
            result.setdefault((face, pos[me.loops[i].vertex_index]), []).append(me.corner_normals[i].vector.copy())
    return result


def test_custom_normals_after_edits(kind):
    """Custom normals are stored relative to the faces around: they look the same after leaving."""
    tools = {
        "inset": lambda: bpy.ops.mesh.inset(thickness=0.03),
        "extrude": lambda: extrude(0.3),
        "delete": lambda: bpy.ops.mesh.delete(type='FACE'),
        "bevel": lambda: bpy.ops.mesh.bevel(offset=0.02),
        "poke": lambda: bpy.ops.mesh.poke(),
        "split": lambda: bpy.ops.mesh.split(),
        "triangulate": lambda: bpy.ops.mesh.quads_convert_to_tris(),
        "dissolve": lambda: bpy.ops.mesh.dissolve_faces(),
    }
    for tool, fn in tools.items():
        reset()
        rnd = random.Random(1)
        bpy.ops.mesh.primitive_uv_sphere_add(segments=24, ring_count=12)
        ob = bpy.context.object
        ob.data.uv_layers.remove(ob.data.uv_layers[0])  # Only normals are counted below.
        ob.data.shade_smooth()
        ob.data.normals_split_custom_set_from_vertices(
            [(v.normal + Vector([rnd.uniform(-0.5, 0.5) for _ in range(3)])).normalized() for v in ob.data.vertices])
        level = add_level(ob, kind)
        for session in range(2):
            tab()
            bpy.context.tool_settings.mesh_select_mode = (False, False, True)
            faces = {rnd.randrange(24, 200) for _ in range(6)}
            faces |= {i + 1 for i in faces}

            def select(bm):
                for i, f in enumerate(bm.faces):
                    f.select_set(i in faces)
            edit(ob, select)
            fn()
            want = corner_normals(shown(ob))
            tab()
            got = corner_normals(evaluated(ob))
            wrong = [k for k in want if k not in got or len(got[k]) != len(want[k]) or
                     (len(want[k]) == 1 and (got[k][0] - want[k][0]).length > 0.01)]
            check(len(got) == len(want) and not wrong, "custom normals after {}, session {}".format(tool, session + 1),
                  "{} of {}".format(len(wrong), len(want)))
        if kind == "modifier" and tool != "bevel":  # Bevel makes many new corners.
            check(level.attribute_edits_num < 400, "only edited normals are stored ({})".format(tool),
                  level.attribute_edits_num)


def test_paint_modes(kind):
    """Weight and Vertex Paint during a session paint the level."""
    ob = cube()
    add_level(ob, kind)
    tab()
    bpy.ops.object.mode_set(mode='WEIGHT_PAINT')
    group = ob.vertex_groups.new(name="Painted")
    group.add([0, 3, 5], 0.7, 'REPLACE')
    bpy.ops.object.mode_set(mode='EDIT')
    leave(ob, "painted weights", lambda me: weights(ob, me))
    check(sum(map(bool, weights(ob, evaluated(ob)).values())) == 3, "on the painted vertices only")


def test_below_changes(kind):
    ob = cube()
    col = ob.data.color_attributes.new("Col", 'FLOAT_COLOR', 'CORNER')
    sub = ob.modifiers.new("Subsurf", 'SUBSURF')
    sub.subdivision_type = 'SIMPLE'
    sub.levels = 2
    group = ob.vertex_groups.new(name="G")
    group.add(range(8), 0.5, 'REPLACE')
    add_level(ob, kind)

    def read(me):
        return weights(ob, me), values(me, "Col")
    tab()
    select_top(ob)
    bpy.context.scene.tool_settings.vertex_group_weight = 1.0
    ob.vertex_groups.active_index = ob.vertex_groups.find("G")
    bpy.ops.object.vertex_group_assign()
    bpy.ops.object.vertex_group_assign_new()

    def paint(bm):
        layer = bm.loops.layers.float_color["Col"]
        for f in bm.faces:
            if f.select:
                for x in f.loops:
                    x[layer] = (1, 1, 0, 1)
    edit(ob, paint)
    leave(ob, "edited above Subdivision", read)
    want = read(evaluated(ob))
    # A corner of the base moves: the values stay on the same elements.
    ob.data.vertices[0].co.x -= 1.0
    ob.data.update()
    count = sum(any(n == "Group" for n, _ in g) for g in weights(ob, evaluated(ob)).values())
    check(count == 25, "the same vertices when the base moves", count)
    ob.data.vertices[0].co.x += 1.0
    ob.data.update()
    sub.levels = 1
    got = weights(ob, evaluated(ob))
    check(all(got[p] == want[0][p] for p in got if p in want[0]), "lower Subdivision level: the points that are left")
    sub.levels = 2
    check(read(evaluated(ob)) == want, "and all of them when it is back")
    # Only elements that are missing below pause; deleting them in the level is not a warning.
    tab()
    select_top(ob)
    bpy.ops.mesh.delete(type='FACE')
    leave(ob, "painted faces deleted later", read)
    if kind == "modifier":
        check(warning(ob) == "", "without a warning", warning(ob))


def test_stack_and_files(kind):
    ob = cube()
    two_groups(ob)
    add_level(ob, kind)

    def read(me):
        return weights(ob, me), values(me, "Col")
    tab()
    select_top(ob)
    ob.vertex_groups.active_index = 0
    bpy.context.scene.tool_settings.vertex_group_weight = 0.6
    bpy.ops.object.vertex_group_assign()
    bpy.ops.geometry.color_attribute_add(name="Col", domain='CORNER', data_type='BYTE_COLOR', color=(0, 1, 1, 1))
    extrude()
    leave(ob, "first level", read)
    second = add_level(ob, kind)
    second.name = "Second"
    tab()
    select_top(ob)
    bpy.context.scene.tool_settings.vertex_group_weight = 0.3
    ob.vertex_groups.active_index = 0
    bpy.ops.object.vertex_group_assign()
    leave(ob, "second level", read)
    want = read(evaluated(ob))

    copy = ob.copy()
    bpy.context.collection.objects.link(copy)
    check(read(evaluated(copy)) == want, "copied object")
    bpy.data.objects.remove(copy)
    path = os.path.join(TMP, kind + ".blend")
    bpy.ops.wm.save_as_mainfile(filepath=path)
    bpy.ops.wm.open_mainfile(filepath=path)
    ob = bpy.data.objects["Cube"]
    activate(ob)
    check(read(evaluated(ob)) == want, "saved and reopened")
    ob.modifiers.active = ob.modifiers["Second"]
    reopen_unchanged(ob, "reopened file", read)
    bpy.ops.object.modifier_apply(modifier="Level")
    bpy.ops.object.modifier_apply(modifier="Second")
    check((weights(ob, ob.data), values(ob.data, "Col")) == want, "applied")


def test_undo(kind):
    ob = cube()
    add_level(ob, kind)
    bpy.ops.ed.undo_push(message="start")
    bpy.ops.object.edit_mode_tab('EXEC_DEFAULT', True)
    select_top(ob)
    bpy.ops.object.vertex_group_assign_new('EXEC_DEFAULT', True)
    bpy.ops.object.edit_mode_tab('EXEC_DEFAULT', True)
    want = weights(ob, evaluated(ob))
    for _ in range(3):
        bpy.ops.ed.undo()
    ob = bpy.context.object
    check(ob.mode == 'OBJECT' and "Group" not in ob.vertex_groups, "undo takes the new group away",
          (ob.mode, ob.vertex_groups.keys()))
    for _ in range(3):
        bpy.ops.ed.redo()
    ob = bpy.context.object
    check(weights(ob, evaluated(ob)) == want, "redo brings it back", weights(ob, evaluated(ob)))


def test_plain_levels_store_nothing_extra(kind):
    if kind != "modifier":
        return
    ob = cube()
    two_groups(ob)
    ob.data.color_attributes.new("Col", 'BYTE_COLOR', 'CORNER')
    level = add_level(ob, kind)
    tab()
    select_top(ob)
    extrude()
    bpy.ops.transform.translate(value=(1, 0, 0))
    tab()
    check(level.attribute_edits_num == 0, "only moves and topology", level.attribute_edits_num)


# Meshes that crashed Inset: name, settings, vertices, faces, edges, selected faces.
CRASHES = (
    ('inset', {'thickness': 0.05, 'depth': -0.05888073188628445, 'use_boundary': True},
     [(0.0, 0.0, 1.0), (-0.42532, -0.30901, 0.85065), (-0.3616, 0.39313, 0.84723), (0.16246, 0.5, 0.85065),
      (-0.52082, 0.50252, 0.65716), (-0.68327, 0.00252, 0.98208), (-0.13561, 0.15828, 0.7387), (-0.56093, -0.15074,
      0.58936), (-0.56093, 0.46729, 0.58936), (-0.39848, 0.96729, 0.26444), (-0.42532, 0.30901, 0.85065), (-0.24467,
      0.753, 0.61338), (0.06146, 0.53059, 0.84723), (-0.26287, 0.80901, 0.52574)],
     [(3, 10, 0), (10, 1, 0), (1, 10, 8, 7), (10, 13, 9, 8), (10, 0, 6, 8), (13, 10, 5, 4), (12, 2, 10, 3), (2, 11,
      13, 10)],
     [(0, 1), (0, 10), (0, 3), (3, 10), (10, 13), (10, 1), (9, 13), (5, 4), (4, 13), (5, 10), (6, 8), (8, 9), (8,
      7), (0, 6), (8, 10), (7, 1), (12, 2), (2, 11), (3, 12), (2, 10), (13, 11)], [0, 1, 2, 4, 5, 6]),
    ('inset', {'thickness': 0.05, 'depth': -0.05607021740874421, 'use_boundary': True},
     [(0.07383, -0.68728, -0.19846), (0.50916, 0.15779, 0.67579), (-0.77989, 0.29172, 0.27465), (-0.52763, 0.47957,
      0.40998), (-0.79755, -0.0226, 0.13311), (-0.88158, 0.5193, 0.1402), (-0.12424, -0.58579, -0.36467), (-0.97267,
      0.34536, 0.28451), (0.02205, -0.65069, -0.22616), (0.68789, 0.07723, 0.52982), (-0.77445, 0.19622, -0.05572),
      (-0.7143, 0.261, 0.49754), (-0.76492, 0.45325, 0.24129), (-0.78774, 0.06459, -0.10694), (-0.65048, 0.3975,
      0.08957), (-0.87201, 0.42854, 0.15538), (-0.08273, -0.63686, -0.41379), (-1.02571, 0.15895, -0.07575),
      (0.58986, 0.15423, 0.87165), (0.92339, 0.05371, 0.48235), (-0.96866, 0.32338, 0.1959), (-0.82019, 0.17819,
      -0.02826), (0.86179, 0.3472, 0.12111), (0.83716, 0.34174, 0.09607), (0.82109, 0.34034, 0.13132), (0.8132,
      0.34403, 0.12757), (-0.98175, 0.29388, 0.12227)],
     [(4, 2, 3, 12), (13, 10, 11, 4), (5, 4, 12, 15), (24, 25, 23, 22), (4, 5, 14, 13), (12, 4, 26, 21), (1, 9, 19,
      18), (4, 11, 20, 17), (8, 0, 6, 16), (4, 5, 7, 17), (2, 4, 11)],
     [(0, 8), (9, 1), (11, 10), (12, 3), (12, 4), (4, 11), (4, 13), (13, 10), (13, 14), (14, 5), (5, 15), (15, 12),
      (5, 4), (6, 16), (19, 18), (17, 20), (7, 17), (8, 16), (11, 20), (21, 12), (4, 17), (9, 19), (18, 1), (5, 7),
      (6, 0), (3, 2), (4, 2), (22, 23), (24, 22), (25, 24), (23, 25), (21, 26), (4, 26), (2, 11)], [1, 4, 5, 7, 9,
      10]),
)


def test_non_manifold_tools(kind):
    if kind != "modifier":
        return
    for i, (tool, settings, verts, faces, edges, selected) in enumerate(CRASHES):
        reset()
        me = bpy.data.meshes.new("Mesh")
        ob = bpy.data.objects.new("Mesh", me)
        bpy.context.collection.objects.link(ob)
        activate(ob)
        bm = bmesh.new()
        points = [bm.verts.new(v) for v in verts]
        for e in edges:
            bm.edges.new([points[v] for v in e])
        for f in faces:
            bm.faces.new([points[v] for v in f])
        bm.to_mesh(me)
        bm.free()
        bpy.ops.object.mode_set(mode='EDIT')
        bpy.context.tool_settings.mesh_select_mode = (False, False, True)

        def select(bm):
            bm.faces.ensure_lookup_table()
            for f in selected:
                bm.faces[f].select_set(True)
        edit(ob, select)
        call(getattr(bpy.ops.mesh, tool), **settings)
        bpy.ops.object.mode_set(mode='OBJECT')
        check(len(me.polygons) >= len(faces), "{} on non-manifold faces ({})".format(tool, i), last_error)


def test_overlapping_faces(kind):
    """Inset and Subdivide on random meshes with overlapping faces and many faces on an edge."""
    if kind != "modifier":
        return
    cases = (("inset", {"thickness": 0.05}, 2, 35), ("subdivide", {"number_cuts": 3}, 3, 20))
    for tool, settings, size, extra in cases:
        reset()
        done = 0
        for seed in range(150):
            rnd = random.Random(seed)
            me = bpy.data.meshes.new("Mesh")
            ob = bpy.data.objects.new("Mesh", me)
            bpy.context.collection.objects.link(ob)
            activate(ob)
            bm = bmesh.new()
            bmesh.ops.create_grid(bm, x_segments=size, y_segments=size)
            bm.verts.ensure_lookup_table()
            for _ in range(extra):
                points = rnd.sample(list(bm.verts), rnd.choice((3, 3, 4)))
                if bm.faces.get(points) is None:
                    bm.faces.new(points)
            bm.loops.layers.color.new("Col")
            bm.normal_update()
            bm.to_mesh(me)
            bm.free()
            bpy.ops.object.mode_set(mode='EDIT')
            bpy.context.tool_settings.mesh_select_mode = (False, tool == "subdivide", tool == "inset")

            def select(bm):
                for item in (bm.faces if tool == "inset" else bm.edges):
                    item.select_set(rnd.random() < 0.6)
            edit(ob, select)
            call(getattr(bpy.ops.mesh, tool), **settings)
            bpy.ops.object.mode_set(mode='OBJECT')
            done += 1
            bpy.data.objects.remove(ob)
            bpy.data.meshes.remove(me)
        check(done == 150, "{} on overlapping faces".format(tool), done)


for name, test in [(k[5:], v) for k, v in list(globals().items()) if k.startswith("test_")]:
    for kind in KINDS:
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
