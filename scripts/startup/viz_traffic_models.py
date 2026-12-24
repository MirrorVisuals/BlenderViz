# SPDX-FileCopyrightText: 2026 BlenderViz
#
# SPDX-License-Identifier: GPL-2.0-or-later

"""Traffic cars from your own car library (for example iMeshh).

The cars stay yours: they are read from your library folder into the scene you work on, never
shipped with BlenderViz. Each car is set up once per scene:
- appended into a hidden "Viz Car Models" collection,
- turned to face +X, centred, standing on the ground,
- its light materials made to follow the traffic (headlights, brake lights, indicators) and its
  paint to take the traffic colours,
- a light stand-in mesh made for the viewport (Blender's own Decimate), while renders use the
  full car, instanced, so every traffic car shares one copy.
"""

import glob
import math
import os
import re

import bpy
from bpy.props import BoolProperty, CollectionProperty, FloatProperty, IntProperty, PointerProperty, StringProperty
from mathutils import Matrix, Vector

LIB = "Viz Car Models"
PREFIX = "model:"


# ---------------------------------------------------------------- finding the cars

def _library_roots(scene):
    roots = []
    if scene.viz_car_models_path:
        roots.append(bpy.path.abspath(scene.viz_car_models_path))
    prefs = bpy.context.preferences
    # Folders set in a library add-on's preferences (the iMeshh add-on keeps its download folder there).
    for key, addon in prefs.addons.items():
        if "imeshh" not in key.lower() or addon.preferences is None:
            continue
        for p in addon.preferences.bl_rna.properties:
            if p.type == 'STRING':
                v = getattr(addon.preferences, p.identifier, "")
                if isinstance(v, str) and v and os.path.isdir(bpy.path.abspath(v)):
                    roots.append(bpy.path.abspath(v))
    for lib in prefs.filepaths.asset_libraries:
        if "imeshh" in (lib.name + lib.path).lower() and os.path.isdir(lib.path):
            roots.append(lib.path)
            roots.append(os.path.dirname(lib.path.rstrip("\\/")))
    out = []
    for r in roots:
        r = os.path.normpath(r)
        if r not in out:
            out.append(r)
    return out


def find_files(scene):
    """Car .blend files under the library folders (Vehicles/Cars, as iMeshh lays them out).
    A library with a folder for its vehicles keeps other things (people, street furniture) in the
    folders beside it: only the vehicles are taken."""
    files = []
    for root in _library_roots(scene):
        ours = [d for d in (os.listdir(root) if os.path.isdir(root) else ())
                if d.lower() in {"vehicle", "vehicles", "car", "cars"} and os.path.isdir(os.path.join(root, d))]
        for pat in ("Vehicles/Cars/*/*.blend", "*/Vehicles/Cars/*/*.blend", "Cars/*/*.blend", "*.blend",
                    "*/*.blend"):
            for f in glob.glob(os.path.join(root, pat)):
                f = os.path.normpath(f)
                if pat == "*/*.blend" and ours and os.path.basename(os.path.dirname(f)) not in ours:
                    continue
                if f not in files and not f.endswith(".blend1"):
                    files.append(f)
    return sorted(files)


def _nice_name(path):
    stem = os.path.splitext(os.path.basename(path))[0]
    stem = re.sub(r"^Vehicles_Cars_", "", stem)
    stem = re.sub(r"_\d+$", "", stem)
    return stem.replace("_", " ").replace("-", " ")


# ---------------------------------------------------------------- materials

def _attr(nt, name):
    a = nt.nodes.new("ShaderNodeAttribute")
    a.attribute_type = 'INSTANCER'  # The traffic car's own value, also through the instancing.
    a.attribute_name = name
    a.location = (-600, -400)
    return a


def _output(nt):
    outs = [n for n in nt.nodes if n.type == 'OUTPUT_MATERIAL']
    return next((n for n in outs if n.is_active_output), outs[0] if outs else None)


def _add_glow(mat, colour, terms):
    """Add an emission driven by the traffic car's properties: terms = [(property, strength)]."""
    nt = mat.node_tree
    out = _output(nt) if nt else None
    if out is None or not out.inputs["Surface"].is_linked:
        return False
    src = out.inputs["Surface"].links[0].from_socket
    em = nt.nodes.new("ShaderNodeEmission")
    em.inputs["Color"].default_value = (*colour, 1.0)
    total = None
    for prop, k in terms:
        mul = nt.nodes.new("ShaderNodeMath")
        mul.operation = 'MULTIPLY'
        mul.inputs[1].default_value = k
        nt.links.new(_attr(nt, prop).outputs["Fac"], mul.inputs[0])
        if total is None:
            total = mul
        else:
            add = nt.nodes.new("ShaderNodeMath")
            add.operation = 'ADD'
            nt.links.new(total.outputs[0], add.inputs[0])
            nt.links.new(mul.outputs[0], add.inputs[1])
            total = add
    nt.links.new(total.outputs[0], em.inputs["Strength"])
    add = nt.nodes.new("ShaderNodeAddShader")
    nt.links.new(src, add.inputs[0])
    nt.links.new(em.outputs[0], add.inputs[1])
    nt.links.new(add.outputs[0], out.inputs["Surface"])
    return True


PAINT_MAIN = ("Base Coat - Color 1", "Color", "Base Color")


def _lum(c):
    return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2]


def _paint(mat):
    """The paint takes the traffic colour (viz_paint) when the car asks for it (viz_paint_on).
    Every colour of the paint (base coats, flakes, the colours used at glancing angles) is
    replaced, except the clear coat; each keeps its brightness next to the main colour."""
    nt = mat.node_tree
    if nt is None:
        return False
    targets = []
    for node in list(nt.nodes):
        if node.type == 'GROUP':
            if node.node_tree is not None and "dirt" in node.node_tree.name.lower():
                continue
            ins = [i for i in node.inputs if i.type == 'RGBA' and "clear coat" not in i.name.lower()]
        elif node.type == 'BSDF_PRINCIPLED':
            ins = [node.inputs["Base Color"]]
        else:
            continue
        targets += [(node, i) for i in ins]
    if not targets:
        return False
    main = [i for n, i in targets if i.name in PAINT_MAIN and not i.is_linked]
    ref = _lum(main[0].default_value) if main else max(_lum(i.default_value) for n, i in targets)
    ref = max(ref, 1e-3)
    on, col = _attr(nt, "viz_paint_on"), _attr(nt, "viz_paint")
    for node, inp in targets:
        k = 1.0 if inp.is_linked else min(3.0, max(0.05, _lum(inp.default_value) / ref))
        sc = nt.nodes.new("ShaderNodeVectorMath")
        sc.operation = 'SCALE'
        sc.inputs["Scale"].default_value = k
        nt.links.new(col.outputs["Color"], sc.inputs[0])
        mix = nt.nodes.new("ShaderNodeMix")
        mix.data_type = 'RGBA'
        mix.location = (node.location.x - 250, node.location.y)
        nt.links.new(on.outputs["Fac"], mix.inputs[0])
        if inp.is_linked:
            nt.links.new(inp.links[0].from_socket, mix.inputs[6])
        else:
            mix.inputs[6].default_value = inp.default_value
        nt.links.new(sc.outputs[0], mix.inputs[7])
        nt.links.new(mix.outputs[2], inp)
    return True


def _role(name):
    n = name.lower()
    if "interior" in n or "ambient" in n or "reverse" in n:
        return None
    if ("car_paint" in n or n.startswith("car paint")) and "roof" not in n:
        return "paint"
    if "indicator" in n or "mirror_light" in n:
        return "indicator"
    if any(k in n for k in ("red_drl", "drl_red", "red_luminus", "taillight", "tail_light", "brake_light",
                            "red_glass", "rear_bulb")):
        return "tail"
    if any(k in n for k in ("luminus_light", "headlight", "drl")):
        return "head"
    return None


HEAD = ((1.0, 0.93, 0.82), [("lights", 6.0)])
TAIL = ((1.0, 0.02, 0.0), [("lights", 1.0), ("brake", 10.0)])
AMBER = (1.0, 0.42, 0.02)


def _patch_materials(coll, to_car):
    """Make the car's lights and paint follow the traffic; indicators are split left / right."""
    import numpy as np
    mats = {s.material for o in list(coll.all_objects) if o.type == 'MESH' for s in o.material_slots if s.material}
    for m in mats:
        if m.get("viz_role"):
            continue
        role = _role(m.name)
        if role == "paint":
            _paint(m)
        elif role == "head":
            _add_glow(m, *HEAD)
        elif role == "tail":
            _add_glow(m, *TAIL)
        m["viz_role"] = role or "-"
    # Indicators: one material on both sides, so faces on the right get a copy driven by ind_r.
    for o in list(coll.all_objects):
        if o.type != 'MESH' or not o.data.polygons:
            continue
        me = o.data
        for i, m in enumerate(list(me.materials)):
            if m is None or m.get("viz_role") != "indicator" or m.get("viz_side"):
                continue
            left = m.copy()
            left.name = m.name + " L"
            right = m.copy()
            right.name = m.name + " R"
            _add_glow(left, AMBER, [("ind_l", 10.0)])
            _add_glow(right, AMBER, [("ind_r", 10.0)])
            left["viz_side"], right["viz_side"] = "L", "R"
            me.materials[i] = left
            me.materials.append(right)
            ri = len(me.materials) - 1
            n = len(me.polygons)
            cen = np.empty(n * 3, np.float32)
            idx = np.empty(n, np.int32)
            me.polygons.foreach_get("center", cen)
            me.polygons.foreach_get("material_index", idx)
            cen = cen.reshape(-1, 3)
            mw = to_car @ o.matrix_world
            ys = cen @ np.array(mw.to_3x3()).T[:, 1] + mw.translation.y
            idx[(idx == i) & (ys < 0.0)] = ri
            me.polygons.foreach_set("material_index", idx)
            me.update()


def _turn_lamp(name, prop):
    """An amber lamp over a lamp of the car: nothing to see while it is off."""
    m = bpy.data.materials.get(name)
    if m is not None:
        return m
    m = bpy.data.materials.new(name)
    m.use_nodes = True
    nt = m.node_tree
    nt.nodes.clear()
    out = nt.nodes.new("ShaderNodeOutputMaterial")
    mix = nt.nodes.new("ShaderNodeMixShader")
    em = nt.nodes.new("ShaderNodeEmission")
    em.inputs["Color"].default_value = (*AMBER, 1.0)
    em.inputs["Strength"].default_value = 12.0
    nt.links.new(_attr(nt, prop).outputs["Fac"], mix.inputs[0])
    nt.links.new(nt.nodes.new("ShaderNodeBsdfTransparent").outputs[0], mix.inputs[1])
    nt.links.new(em.outputs[0], mix.inputs[2])
    nt.links.new(mix.outputs[0], out.inputs["Surface"])
    m["viz_role"] = "-"
    return m


def _add_indicators(coll, to_car):
    """Turn signals for the corners of a car that has none: the outer part of its headlight or rear light
    there again, a little proud of it, in amber."""
    import numpy as np
    have, lamps = set(), {}
    for o in list(coll.all_objects):
        if o.type != 'MESH' or not o.data.polygons or o.name.startswith("WGT"):
            continue
        me = o.data
        role = [(m.get("viz_role") if m else None) for m in me.materials]
        if not {"head", "tail", "indicator"} & set(role):
            continue
        mw = to_car @ o.matrix_world
        for p in me.polygons:
            k = role[p.material_index] if p.material_index < len(role) else None
            if k not in {"head", "tail", "indicator"}:
                continue
            c = mw @ p.center
            corner = (c.x > 0.0, c.y > 0.0)
            if k == "indicator":
                if abs(c.x) > 1.0:                     # on a mirror it is not enough
                    have.add(corner)
            elif (k == "head") == corner[0]:
                lamps.setdefault(corner, []).append((o, p.index, abs(c.y), p.area))
    made = 0
    for corner, faces in lamps.items():
        if corner in have:
            continue
        ys = np.array([f[2] for f in faces])
        cut = ys.max() - max(0.10, 0.35 * (ys.max() - max(ys.min(), 0.35 * ys.max())))
        co, fs = [], []
        for o, i, y, _a in faces:
            if y < cut:
                continue
            p, mw = o.data.polygons[i], o.matrix_world
            n = (mw.to_3x3().inverted_safe().transposed() @ p.normal).normalized()
            fs.append(range(len(co), len(co) + len(p.vertices)))
            co += [mw @ o.data.vertices[v].co + n * 0.003 for v in p.vertices]
        if not fs:
            continue
        side = "L" if corner[1] else "R"
        me = bpy.data.meshes.new("Viz Indicator")
        me.from_pydata(co, [], [tuple(f) for f in fs])
        me.materials.append(_turn_lamp("Viz Turn Lamp " + side, "ind_l" if corner[1] else "ind_r"))
        ob = bpy.data.objects.new("Viz Indicator %s %s" % ("Front" if corner[0] else "Rear", side), me)
        coll.objects.link(ob)
        made += 1
    return made


# ---------------------------------------------------------------- one car

def _frame(coll):
    """The matrix that turns the car to face +X, centred, standing on z = 0, and its size."""
    obs = list(coll.all_objects)
    wheels = {"ft": [], "bk": []}
    for o in obs:
        m = re.search(r"wheel\.(Ft|Bk)\.[LR]", o.name, re.I)
        if m and "brake" not in o.name.lower():
            wheels[m.group(1).lower()].append(o.matrix_world.translation.copy())
    meshes = [o for o in obs if o.type == 'MESH' and o.data.polygons and not o.name.startswith("WGT")]
    pts = [o.matrix_world @ Vector(c) for o in meshes for c in o.bound_box]
    if not pts:
        return None
    if wheels["ft"] and wheels["bk"]:
        f = sum(wheels["ft"], Vector()) / len(wheels["ft"]) - sum(wheels["bk"], Vector()) / len(wheels["bk"])
    else:
        f = Vector((0.0, -1.0, 0.0))  # iMeshh cars face -Y.
    a = math.atan2(f.y, f.x)
    rot = Matrix.Rotation(-a, 4, 'Z')
    q = [rot @ p for p in pts]
    lo = Vector((min(p.x for p in q), min(p.y for p in q), min(p.z for p in q)))
    hi = Vector((max(p.x for p in q), max(p.y for p in q), max(p.z for p in q)))
    centre = Vector(((lo.x + hi.x) / 2, (lo.y + hi.y) / 2, lo.z))
    return Matrix.Translation(-centre) @ rot, hi - lo


def _proxy(scene, coll, to_car, faces, name):
    """A light stand-in for the viewport: every part in the car's frame, joined, then simplified
    (in C++, by vertex clustering) to about `faces` faces, keeping the materials."""
    import numpy as np
    import _viz_traffic
    dg = bpy.context.evaluated_depsgraph_get()
    cos, lss, cvs, mis, mats = [], [], [], [], []
    nv = nc = total = 0
    for o in list(coll.all_objects):
        if o.type != 'MESH' or o.name.startswith("WGT"):
            continue
        me = bpy.data.meshes.new_from_object(o.evaluated_get(dg), depsgraph=dg)
        n, m = len(me.vertices), len(me.polygons)
        if m:
            co = np.empty(n * 3, np.float32)
            me.attributes["position"].data.foreach_get("vector", co)
            mw = np.array(to_car @ o.matrix_world, np.float32)
            co = co.reshape(-1, 3) @ mw[:3, :3].T + mw[:3, 3]
            cv = np.empty(len(me.loops), np.int32)
            me.attributes[".corner_vert"].data.foreach_get("value", cv)
            ls = np.empty(m, np.int32)
            me.polygons.foreach_get("loop_start", ls)
            mi = np.zeros(m, np.int32)
            if "material_index" in me.attributes:
                me.attributes["material_index"].data.foreach_get("value", mi)
            loc = []
            for mat in me.materials:
                if mat not in mats:
                    mats.append(mat)
                loc.append(mats.index(mat))
            mi = np.array(loc or [0], np.int32)[np.clip(mi, 0, max(0, len(loc) - 1))]
            cos.append(co.ravel())
            cvs.append(cv + nv)
            lss.append(ls + nc)
            mis.append(mi)
            nv += n
            nc += len(cv)
            total += m
        bpy.data.meshes.remove(me)
    co, ls, cv, mi, cell = _viz_traffic.simplify(
        np.concatenate(cos).astype(np.float32).tobytes(), np.concatenate(lss).astype(np.int32).tobytes(),
        np.concatenate(cvs).astype(np.int32).tobytes(), np.concatenate(mis).astype(np.int32).tobytes(), faces)
    co, ls = np.frombuffer(co, np.float32), np.frombuffer(ls, np.int32)
    cv, mi = np.frombuffer(cv, np.int32), np.frombuffer(mi, np.int32)
    out = bpy.data.meshes.new(name)
    out.vertices.add(len(co) // 3)
    out.loops.add(len(cv))
    out.polygons.add(len(ls))
    out.attributes["position"].data.foreach_set("vector", co)
    out.attributes[".corner_vert"].data.foreach_set("value", cv)
    out.polygons.foreach_set("loop_start", ls)
    out.attributes.new("material_index", 'INT', 'FACE').data.foreach_set("value", mi)
    out.update(calc_edges=True)
    for m in mats:
        out.materials.append(m)
    return out, total


WHEEL = re.compile(r"wheel\.(Ft|Bk)\.([LR])", re.I)
BRAKE = re.compile(r"brake\.(Ft|Bk)\.([LR])", re.I)


def _corner(o):
    """('wheel' or 'brake', 'ft' or 'bk', 'L' or 'R', the corner's root object) for a wheel part."""
    p = o
    while p is not None:
        n = p.name.lower()
        m = BRAKE.search(p.name)
        if m:
            return "brake", m.group(1).lower(), m.group(2).upper(), p
        m = WHEEL.search(p.name)
        if m and "brake" not in n:
            return "wheel", m.group(1).lower(), m.group(2).upper(), p
        p = p.parent
    return None


def _off_axle(o, root, to_car):
    """A part hung on a wheel that is not round about the axle (a brake caliper): it must not roll."""
    if o.type != 'MESH' or not o.data.polygons:
        return False
    m = to_car @ o.matrix_world
    pts = [m @ Vector(b) for b in o.bound_box]
    c = sum(pts, Vector()) / 8
    axle = to_car @ root.matrix_world.translation
    sx = max(p.x for p in pts) - min(p.x for p in pts)
    sz = max(p.z for p in pts) - min(p.z for p in pts)
    return math.hypot(c.x - axle.x, c.z - axle.z) > 0.02 or abs(sx - sz) > 0.1 * max(sx, sz, 1e-6)


def _split(coll, to_car=Matrix()):
    """Sort the car's objects into a body collection and one per wheel / brake, so the wheels can
    turn. Returns {part key: collection} with keys "body" and (kind, axle, side)."""
    parts = {c.get("viz_part"): c for c in coll.children if c.get("viz_part")}
    if parts:
        return {("body" if k == "body" else tuple(k.split(":"))): c for k, c in parts.items()}
    out = {}
    for o in list(coll.all_objects):
        k = _corner(o)
        if k is not None and k[0] == "wheel" and _off_axle(o, k[3], to_car):
            k = ("brake",) + tuple(k[1:])
        key = ("body" if k is None else (k[0], k[1], k[2]))
        sub = out.get(key)
        if sub is None:
            sub = bpy.data.collections.new("%s %s" % (coll.name, key if key == "body" else " ".join(key)))
            sub["viz_part"] = "body" if key == "body" else ":".join(key)
            coll.children.link(sub)
            out[key] = sub
        for c in list(o.users_collection):
            if c is coll or c.name in [x.name for x in coll.children_recursive]:
                c.objects.unlink(o)
        sub.objects.link(o)
    return out


def _wheel_centres(coll, to_car):
    """Centre (in the car's frame) and radius of each wheel corner, from its round parts:
    {(axle, side): (centre, radius)}."""
    boxes = {}
    for o in list(coll.all_objects):
        k = _corner(o)
        if k is None or k[0] != "wheel" or o.type != 'MESH' or not o.data.polygons or _off_axle(o, k[3], to_car):
            continue
        m = to_car @ o.matrix_world
        for b in o.bound_box:
            boxes.setdefault((k[1], k[2]), []).append(m @ Vector(b))
    out = {}
    for key, pts in boxes.items():
        lo = Vector((min(p.x for p in pts), min(p.y for p in pts), min(p.z for p in pts)))
        hi = Vector((max(p.x for p in pts), max(p.y for p in pts), max(p.z for p in pts)))
        out[key] = ((lo + hi) / 2, (hi.z - lo.z) / 2)
    return out


def _group(name, coll, to_car):
    """Viewport: the stand-in (the object's own mesh). Render: the full car, instanced, its wheels
    turned by Spin and the front ones steered by Steer (keyed per car by the traffic)."""
    parts = _split(coll, to_car)
    centres = _wheel_centres(coll, to_car)
    ng = bpy.data.node_groups.new("Viz Car " + name, 'GeometryNodeTree')
    ng.interface.new_socket("Geometry", in_out='INPUT', socket_type='NodeSocketGeometry')
    spin = ng.interface.new_socket("Spin", in_out='INPUT', socket_type='NodeSocketFloat')
    steer = ng.interface.new_socket("Steer", in_out='INPUT', socket_type='NodeSocketFloat')
    roll = ng.interface.new_socket("Roll", in_out='INPUT', socket_type='NodeSocketFloat')
    pitch = ng.interface.new_socket("Pitch", in_out='INPUT', socket_type='NodeSocketFloat')
    ng.interface.new_socket("Geometry", in_out='OUTPUT', socket_type='NodeSocketGeometry')
    # The body leans about a point between the wheels, at wheel-centre height.
    pivot = (sum((c for c, r in centres.values()), Vector()) / len(centres)) if centres else Vector((0, 0, 0.33))
    n, L = ng.nodes, ng.links
    gi, go = n.new("NodeGroupInput"), n.new("NodeGroupOutput")
    join = n.new("GeometryNodeJoinGeometry")
    y = 0

    def rot(sock, axis):
        cx = n.new("ShaderNodeCombineXYZ")
        L.new(sock, cx.inputs[axis])
        e = n.new("FunctionNodeEulerToRotation")
        L.new(cx.outputs[0], e.inputs[0])
        return e.outputs[0]

    for key, sub in sorted(parts.items(), key=lambda kv: str(kv[0])):
        ci = n.new("GeometryNodeCollectionInfo")
        ci.transform_space = 'ORIGINAL'
        ci.inputs["Collection"].default_value = sub
        ci.location = (0, y)
        m = to_car @ Matrix.Translation(sub.instance_offset)
        tf = n.new("GeometryNodeTransform")
        tf.inputs["Translation"].default_value = m.translation
        tf.inputs["Rotation"].default_value = m.to_euler()
        tf.location = (200, y)
        L.new(ci.outputs[0], tf.inputs["Geometry"])
        last = tf
        if key != "body" and (key[1], key[2]) in centres:
            kind, axle, side = key
            c = centres[(axle, side)][0]
            to0 = n.new("GeometryNodeTransform")
            to0.inputs["Translation"].default_value = -c
            L.new(last.outputs[0], to0.inputs["Geometry"])
            last = to0
            if kind == "wheel":
                sp = n.new("GeometryNodeTransform")
                L.new(rot(gi.outputs[spin.identifier], 1), sp.inputs["Rotation"])
                L.new(last.outputs[0], sp.inputs["Geometry"])
                last = sp
            if axle == "ft":
                st = n.new("GeometryNodeTransform")
                L.new(rot(gi.outputs[steer.identifier], 2), st.inputs["Rotation"])
                L.new(last.outputs[0], st.inputs["Geometry"])
                last = st
            back = n.new("GeometryNodeTransform")
            back.inputs["Translation"].default_value = c
            L.new(last.outputs[0], back.inputs["Geometry"])
            last = back
        elif key == "body":
            to0 = n.new("GeometryNodeTransform")
            to0.inputs["Translation"].default_value = -pivot
            L.new(last.outputs[0], to0.inputs["Geometry"])
            cx = n.new("ShaderNodeCombineXYZ")
            L.new(gi.outputs[roll.identifier], cx.inputs[0])
            L.new(gi.outputs[pitch.identifier], cx.inputs[1])
            e = n.new("FunctionNodeEulerToRotation")
            L.new(cx.outputs[0], e.inputs[0])
            lean = n.new("GeometryNodeTransform")
            L.new(e.outputs[0], lean.inputs["Rotation"])
            L.new(to0.outputs[0], lean.inputs["Geometry"])
            back = n.new("GeometryNodeTransform")
            back.inputs["Translation"].default_value = pivot
            L.new(lean.outputs[0], back.inputs["Geometry"])
            last = back
        L.new(last.outputs[0], join.inputs[0])
        y -= 300
    isv = n.new("GeometryNodeIsViewport")
    sw = n.new("GeometryNodeSwitch")
    sw.input_type = 'GEOMETRY'
    L.new(isv.outputs[0], sw.inputs[0])
    L.new(join.outputs[0], sw.inputs[1])
    L.new(gi.outputs[0], sw.inputs[2])
    L.new(sw.outputs[0], go.inputs[0])
    gi.location, join.location, isv.location, sw.location, go.location = (-400, 0), (1400, 0), (1400, 200), (1600, 0), (1800, 0)
    ng["spin"], ng["steer"] = spin.identifier, steer.identifier
    ng["roll"], ng["pitch"] = roll.identifier, pitch.identifier
    ng["viz_version"] = 6
    rs = [r for c, r in centres.values() if r > 0.05]
    ng["radius"] = sum(rs) / len(rs) if rs else 0.33
    ft = [c for (ax, sd), (c, r) in centres.items() if ax == "ft"]
    bk = [c for (ax, sd), (c, r) in centres.items() if ax == "bk"]
    ng["wheelbase"] = (sum(ft, Vector()) / len(ft) - sum(bk, Vector()) / len(bk)).length if ft and bk else 2.8
    return ng


def _library(scene):
    lib = bpy.data.collections.get(LIB)
    if lib is None:
        lib = bpy.data.collections.new(LIB)
    if lib.name not in scene.collection.children:
        scene.collection.children.link(lib)
    return lib


def _exclude(scene, coll, state):
    def walk(lc):
        if lc.collection == coll:
            return lc
        for c in lc.children:
            r = walk(c)
            if r:
                return r
        return None
    for vl in scene.view_layers:
        lc = walk(vl.layer_collection)
        if lc is not None:
            lc.exclude = state


def _car_sized(size):
    """Is this as big as a car, a van or a lorry? Not a bicycle, a person, a lamp post or a city bus."""
    return 2.0 <= size.x <= 10.0 and 1.1 <= size.y <= 3.5 and 0.8 <= size.z <= 4.5 and size.x > size.y


def load(scene, entry):
    """Set up one car of the library in this scene (once)."""
    if entry.collection and entry.proxy and entry.group:
        if entry.group.get("viz_version", 0) < 6:
            # Set up by an older version (posed wheels, paint flakes kept, no body lean): set the car up again.
            unload(entry)
            return load(scene, entry)
        if entry.group.get("spin") is None:
            # Set up before the wheels turned: split the car and rebuild its node group.
            fr = _frame(entry.collection)
            if fr is not None:
                old = entry.group
                entry.group = _group(entry.name, entry.collection, fr[0])
                for u in bpy.data.objects:
                    for md in u.modifiers:
                        if md.type == 'NODES' and md.node_group == old:
                            md.node_group = entry.group
                bpy.data.node_groups.remove(old)
        return True
    path = bpy.path.abspath(entry.filepath)
    if not os.path.isfile(path):
        return False
    stem = os.path.splitext(os.path.basename(path))[0]
    with bpy.data.libraries.load(path, link=False) as (src, dst):
        names = [c for c in src.collections if c == stem] or list(src.collections[:1])
        dst.collections = names
    coll = dst.collections[0] if dst.collections else None
    if coll is None:                             # no car in it (cars are collections)
        entry.use = False
        return False
    lib = _library(scene)
    _exclude(scene, lib, False)
    lib.children.link(coll)
    # The car rigs are saved posed (front wheels steered): set them to the rest pose, wheels straight.
    for o in list(coll.all_objects):
        if o.type == 'ARMATURE':
            o.data.pose_position = 'REST'
    bpy.context.view_layer.update()
    fr = _frame(coll)
    if fr is None or not _car_sized(fr[1]):      # nothing to see in it, or no car: leave nothing behind
        entry.collection = coll
        unload(entry)
        entry.use = False                        # (else every build would read the file again)
        _exclude(scene, lib, True)
        return False
    to_car, size = fr
    _patch_materials(coll, to_car)
    _add_indicators(coll, to_car)
    proxy, total = _proxy(scene, coll, to_car, scene.viz_car_proxy_faces, "Viz Car Proxy " + entry.name)
    entry.collection, entry.proxy = coll, proxy
    entry.group = _group(entry.name, coll, to_car)
    entry.length, entry.width, entry.height = size.x, size.y, size.z
    entry.faces = total
    _exclude(scene, lib, True)
    return True


def ensure_loaded(scene):
    for e in scene.viz_car_models:
        if e.use and e.weight > 0:
            load(scene, e)


def model_types(scene):
    """Traffic car types, as in CAR_TYPES: (kind, length, width, height, -, -, -, weight)."""
    out = []
    for e in scene.viz_car_models:
        if e.use and e.weight > 0 and e.proxy and e.group:
            out.append((PREFIX + e.name, e.length, e.width, e.height, 0.0, 0.0, 0.0, e.weight))
    return out


def new_car(scene, name, kind):
    e = scene.viz_car_models.get(kind[len(PREFIX):])
    ob = bpy.data.objects.new(name, e.proxy)
    md = ob.modifiers.new("Car Model", 'NODES')
    md.node_group = e.group
    return ob


def unload(entry):
    coll = entry.collection
    if coll is not None:
        for o in list(coll.all_objects):
            bpy.data.objects.remove(o)
        for c in list(coll.children_recursive):
            bpy.data.collections.remove(c)
        bpy.data.collections.remove(coll)
    if entry.proxy is not None:
        bpy.data.meshes.remove(entry.proxy)
    if entry.group is not None:
        bpy.data.node_groups.remove(entry.group)
    entry.collection = entry.proxy = entry.group = None


# ---------------------------------------------------------------- UI

class VizCarModel(bpy.types.PropertyGroup):
    filepath: StringProperty(name="File", subtype='FILE_PATH')
    use: BoolProperty(name="Use", default=True, description="Use this car in the traffic")
    weight: IntProperty(name="Share", default=3, min=0, max=10, description="How often this car comes")
    collection: PointerProperty(type=bpy.types.Collection)
    proxy: PointerProperty(type=bpy.types.Mesh)
    group: PointerProperty(type=bpy.types.NodeTree)
    length: FloatProperty()
    width: FloatProperty()
    height: FloatProperty()
    faces: IntProperty()


class TRAFFIC_UL_car_models(bpy.types.UIList):
    def draw_item(self, context, layout, data, item, icon, active_data, active_property, index):
        row = layout.row(align=True)
        row.prop(item, "use", text="")
        row.label(text=item.name, icon='CHECKMARK' if item.proxy else 'IMPORT')
        row.prop(item, "weight", text="")


class TRAFFIC_OT_find_car_models(bpy.types.Operator):
    bl_idname = "traffic.find_car_models"
    bl_label = "Find Cars"
    bl_description = "Look for car models in your library folder (and the iMeshh library, if you have it)"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        sc = context.scene
        have = {bpy.path.abspath(e.filepath) for e in sc.viz_car_models}
        n = 0
        for f in find_files(sc):
            if f in have:
                continue
            e = sc.viz_car_models.add()
            name = _nice_name(f)
            while name in {x.name for x in sc.viz_car_models if x != e}:
                name += " 2"
            e.name, e.filepath = name, f
            n += 1
        if not sc.viz_car_models:
            self.report({'WARNING'}, "No car models found: choose your library folder")
        else:
            self.report({'INFO'}, "%d new car models found" % n)
        return {'FINISHED'}


class TRAFFIC_OT_load_car_models(bpy.types.Operator):
    bl_idname = "traffic.load_car_models"
    bl_label = "Load Cars"
    bl_description = "Set up the chosen cars in this scene (once): read, turned, lights hooked up, viewport stand-ins made"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        import time
        t0 = time.time()
        n = 0
        left_out = []
        for e in context.scene.viz_car_models:
            if e.use and not e.proxy:
                if load(context.scene, e):
                    n += 1
                elif not e.use:
                    left_out.append(e.name)
        self.report({'INFO'}, "%d cars loaded in %.1f s" % (n, time.time() - t0))
        if left_out:
            self.report({'WARNING'}, "Not a car, switched off: " + ", ".join(left_out))
        return {'FINISHED'}


class TRAFFIC_OT_unload_car_model(bpy.types.Operator):
    bl_idname = "traffic.unload_car_model"
    bl_label = "Remove Car From Scene"
    bl_description = "Remove the set-up copy of the active car from this scene (your library file is not touched)"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        sc = context.scene
        if 0 <= sc.viz_car_models_index < len(sc.viz_car_models):
            entry = sc.viz_car_models[sc.viz_car_models_index]
            unload(entry)
            entry.use = False                    # (else the next build would set it up again)
        return {'FINISHED'}


def draw(layout, context):
    sc = context.scene
    box = layout.box()
    box.label(text="Car Models", icon='AUTO')
    row = box.row(align=True)
    row.prop(sc, "viz_car_models_path", text="")
    row.operator("traffic.find_car_models", text="", icon='VIEWZOOM')
    if sc.viz_car_models:
        box.template_list("TRAFFIC_UL_car_models", "", sc, "viz_car_models", sc, "viz_car_models_index", rows=3)
        row = box.row(align=True)
        row.operator("traffic.load_car_models", icon='IMPORT')
        row.operator("traffic.unload_car_model", text="", icon='TRASH')
        col = box.column(align=True)
        col.prop(sc, "viz_car_models_only")
        col.prop(sc, "viz_car_models_paint")
        col.prop(sc, "viz_car_proxy_faces")
        col.prop(sc, "viz_car_lean")
        if 0 <= sc.viz_car_models_index < len(sc.viz_car_models):
            e = sc.viz_car_models[sc.viz_car_models_index]
            if e.proxy:
                box.label(text="%.2f x %.2f x %.2f m, %d faces (viewport %d)" % (
                    e.length, e.width, e.height, e.faces, len(e.proxy.polygons)))


CLASSES = (VizCarModel, TRAFFIC_UL_car_models, TRAFFIC_OT_find_car_models, TRAFFIC_OT_load_car_models,
           TRAFFIC_OT_unload_car_model)


def register():
    for c in CLASSES:
        bpy.utils.register_class(c)
    S = bpy.types.Scene
    S.viz_car_models = CollectionProperty(type=VizCarModel)
    S.viz_car_models_index = IntProperty()
    S.viz_car_models_path = StringProperty(
        name="Car Library", subtype='DIR_PATH',
        description="Folder with your car models (.blend). The iMeshh library is found by itself")
    S.viz_car_models_only = BoolProperty(
        name="Only These Cars", default=True,
        description="Use only the loaded car models, not the simple built-in cars")
    S.viz_car_models_paint = BoolProperty(
        name="Traffic Colours", default=True,
        description="Paint the cars in the traffic colours (off: keep each model's own paint)")
    S.viz_car_proxy_faces = IntProperty(
        name="Viewport Faces", default=20000, min=2000, max=200000,
        description="Faces of the stand-in each car shows in the viewport (renders use the full car)")
    S.viz_car_lean = FloatProperty(
        name="Body Lean", default=1.0, min=0.0, soft_max=3.0,
        description="How much the car bodies lean on their suspension in bends and dip when braking "
                    "(0: off; renders only, used at the next traffic rebuild)")


def unregister():
    S = bpy.types.Scene
    for p in ("viz_car_lean", "viz_car_proxy_faces", "viz_car_models_paint", "viz_car_models_only", "viz_car_models_path",
              "viz_car_models_index", "viz_car_models"):
        delattr(S, p)
    for c in reversed(CLASSES):
        bpy.utils.unregister_class(c)
