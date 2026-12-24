# SPDX-FileCopyrightText: 2026 Blender Authors
#
# SPDX-License-Identifier: Apache-2.0

# Extrude Manifold (solid) stress test: hard shapes, selections, scales and mesh data, and random
# meshes. Results are not compared with stored numbers but with an independent calculation: the
# winding number of the plain extrude (before any Boolean) is 1 or more exactly where the solid
# must be, whatever the shape and direction.
#
# ./blender.bin --background --factory-startup --python tests/python/bl_mesh_extrude_manifold_stress.py -- [options]
#   (none)            all the named cases, in one process
#   --list            names of the cases
#   --case NAME       one case
#   --fuzz SEED N S   N random cases from SEED on, at most S seconds; prints the seed of each first
import math
import random
import sys
import time

import bmesh
import bpy
import numpy as np
from mathutils import Matrix, Vector

CASES = {}
problems = []
notes = []


def case(fn):
    CASES[fn.__name__] = fn
    return fn


def problem(kind, text):
    problems.append((kind, text))


def expect(cond, kind, text):
    if not cond:
        problem(kind, text)


# ---------------------------------------------------------------------------------------------
# Meshes.

def new_object(build, name="Test"):
    me = bpy.data.meshes.new(name)
    bm = bmesh.new()
    build(bm)
    bm.normal_update()
    bm.to_mesh(me)
    bm.free()
    ob = bpy.data.objects.new(name, me)
    bpy.context.scene.collection.objects.link(ob)
    activate(ob)
    return ob


def activate(*obs):
    for o in bpy.context.scene.objects:
        o.select_set(o in obs)
    bpy.context.view_layer.objects.active = obs[0]


def add_box(bm, lo, hi, flip=False):
    res = bmesh.ops.create_cube(bm, size=1.0)
    lo, hi = Vector(lo), Vector(hi)
    for v in res["verts"]:
        v.co = Vector([lo[i] + (v.co[i] + 0.5) * (hi[i] - lo[i]) for i in range(3)])
    if flip:
        faces = {f for v in res["verts"] for f in v.link_faces}
        bmesh.ops.reverse_faces(bm, faces=list(faces))


def box(lo=(-1, -1, -1), hi=(1, 1, 1)):
    return lambda bm: add_box(bm, lo, hi)


def grid_box(cuts, size=2.0):
    def build(bm):
        bmesh.ops.create_cube(bm, size=size)
        if cuts:
            bmesh.ops.subdivide_edges(bm, edges=bm.edges[:], cuts=cuts, use_grid_fill=True)
    return build


def prism(outline, z0=0.0, z1=1.0, scale_top=1.0):
    def build(bm):
        low = [bm.verts.new((x, y, z0)) for x, y in outline]
        top = [bm.verts.new((x * scale_top, y * scale_top, z1)) for x, y in outline]
        bm.faces.new(low[::-1])
        bm.faces.new(top)
        n = len(outline)
        for i in range(n):
            j = (i + 1) % n
            bm.faces.new((low[i], low[j], top[j], top[i]))
    return build


def uv_sphere(u=16, v=8, r=1.0):
    return lambda bm: bmesh.ops.create_uvsphere(bm, u_segments=u, v_segments=v, radius=r)


def torus(major=24, minor=12, r=1.0, s=0.35):
    def build(bm):
        ring = [[bm.verts.new(((r + s * math.cos(b)) * math.cos(a), (r + s * math.cos(b)) * math.sin(a),
                                s * math.sin(b)))
                 for b in [2 * math.pi * j / minor for j in range(minor)]]
                for a in [2 * math.pi * i / major for i in range(major)]]
        for i in range(major):
            for j in range(minor):
                i2, j2 = (i + 1) % major, (j + 1) % minor
                bm.faces.new((ring[i][j], ring[i2][j], ring[i2][j2], ring[i][j2]))
    return build


C_SHAPE = [(0, 0), (3, 0), (3, 1), (1, 1), (1, 2), (3, 2), (3, 3), (0, 3)]


def center(f):
    return f.calc_center_median()


def facing(axis, sign=1):
    return lambda f: f.normal[axis] * sign > 0.9


def near(point, count=1):
    """The `count` faces closest to a point."""
    point = Vector(point)

    def pick_all(bm):
        faces = sorted(bm.faces, key=lambda f: (center(f) - point).length)
        return set(faces[:count])
    pick_all.whole = True
    return pick_all


# ---------------------------------------------------------------------------------------------
# The independent calculation.

def winding(tris, points):
    """Winding number of each point (sum of the solid angles of the triangles)."""
    out = np.zeros(len(points))
    if len(tris) == 0:
        return out
    step = max(1, 1_500_000 // len(tris))
    for s in range(0, len(points), step):
        p = points[s:s + step]
        a, b, c = (tris[None, :, i, :] - p[:, None, :] for i in range(3))
        la, lb, lc = (np.linalg.norm(x, axis=2) for x in (a, b, c))
        num = np.einsum('ijk,ijk->ij', a, np.cross(b, c))
        den = (la * lb * lc + np.einsum('ijk,ijk->ij', a, b) * lc +
               np.einsum('ijk,ijk->ij', b, c) * la + np.einsum('ijk,ijk->ij', c, a) * lb)
        out[s:s + step] = np.sum(2.0 * np.arctan2(num, den), axis=1) / (4 * math.pi)
    return out


def triangles(bm, faces=None, move=None):
    tris = [[l.vert.co[:] for l in t] for t in bm.calc_loop_triangles()
            if faces is None or t[0].face in faces]
    arr = np.array(tris, dtype=np.float64).reshape(-1, 3, 3)
    return arr if move is None else arr + np.array(move, dtype=np.float64)


def connected(faces):
    seen, stack = set(faces), list(faces)
    while stack:
        f = stack.pop()
        for v in f.verts:
            for g in v.link_faces:
                if g not in seen:
                    seen.add(g)
                    stack.append(g)
    return seen


def plain_extrude(bm, caps, faces, move):
    """Triangles of `faces` with `caps` moved and joined by walls, nothing cut or merged."""
    walls = []
    m = Vector(move)
    for f in caps:
        for l in f.loops:
            if l.link_loop_radial_next.face not in caps:
                a, b = l.vert.co, l.link_loop_next.vert.co
                walls += [[a[:], b[:], (b + m)[:]], [a[:], (b + m)[:], (a + m)[:]]]
    return np.concatenate([triangles(bm, faces - caps), triangles(bm, caps, move),
                           np.array(walls, dtype=np.float64).reshape(-1, 3, 3)])


# ---------------------------------------------------------------------------------------------
# Mesh data that must survive: read by position, so it can be compared after the extrude.

def decorate(ob, shape_key=False, normals=False):
    """Give every element its own values in every kind of layer."""
    me = ob.data
    rnd = random.Random(1)
    for i in range(3):
        me.materials.append(bpy.data.materials.new(f"M{i}"))
    for p in me.polygons:
        p.material_index = rnd.randrange(3)
        p.use_smooth = rnd.random() < 0.5
    for name in ("UVMap", "Second"):
        uv = me.uv_layers.new(name=name)
        for d in uv.data:
            d.uv = (rnd.random(), rnd.random())
    for name, kind, domain in (("weight_v", 'FLOAT', 'POINT'), ("vec_v", 'FLOAT_VECTOR', 'POINT'),
                               ("crease_vert", 'FLOAT', 'POINT'), ("bevel_weight_vert", 'FLOAT', 'POINT'),
                               ("crease_edge", 'FLOAT', 'EDGE'), ("bevel_weight_edge", 'FLOAT', 'EDGE'),
                               ("int_f", 'INT', 'FACE'), ("color_c", 'BYTE_COLOR', 'CORNER')):
        at = me.attributes.new(name, kind, domain)
        for d in at.data:
            if kind == 'FLOAT':
                d.value = rnd.random()
            elif kind == 'INT':
                d.value = rnd.randrange(1000)
            elif kind == 'FLOAT_VECTOR':
                d.vector = (rnd.random(), rnd.random(), rnd.random())
            else:
                d.color = (rnd.random(), rnd.random(), rnd.random(), 1)
    for e in me.edges:
        e.use_seam = rnd.random() < 0.3
        e.use_edge_sharp = rnd.random() < 0.3
    for name in ("GroupA", "GroupB"):
        vg = ob.vertex_groups.new(name=name)
        for v in me.vertices:
            if rnd.random() < 0.7:
                vg.add([v.index], rnd.random(), 'REPLACE')
    if normals:
        me.normals_split_custom_set([(Vector(me.corner_normals[i].vector) +
                                      Vector((rnd.random(), rnd.random(), rnd.random())) * 0.3).normalized()
                                     for i in range(len(me.loops))])
    if shape_key:
        ob.shape_key_add(name="Basis")
        key = ob.shape_key_add(name="Key")
        for i, d in enumerate(key.data):
            d.co = me.vertices[i].co + Vector((0, 0, rnd.random()))


def snapshot(ob):
    """{layer: {position key: value}} for every layer of an object that is in Object Mode."""
    me = ob.data
    size = max([1e-9] + [max(abs(c) for c in v.co) for v in me.vertices])

    def pos(i):
        return tuple(round(c / size * 2e4) for c in me.vertices[i].co)
    vkey = [pos(i) for i in range(len(me.vertices))]
    ekey = [frozenset(vkey[i] for i in e.vertices) for e in me.edges]
    fkey = [frozenset(vkey[i] for i in p.vertices) for p in me.polygons]
    ckey = [None] * len(me.loops)
    for p in me.polygons:
        for li in p.loop_indices:
            ckey[li] = (fkey[p.index], vkey[me.loops[li].vertex_index])
    keys = {'POINT': vkey, 'EDGE': ekey, 'FACE': fkey, 'CORNER': ckey}
    out = {}
    for at in me.attributes:
        if at.name.startswith(".") or at.name in ("position", "custom_normal"):
            continue
        # A boolean layer that is missing means False: keep only the True ones comparable below.
        prop = {'FLOAT_VECTOR': "vector", 'FLOAT2': "vector", 'FLOAT_COLOR': "color",
                'BYTE_COLOR': "color"}.get(at.data_type, "value")
        layer = {}
        for i, d in enumerate(at.data):
            v = getattr(d, prop)
            layer[keys[at.domain][i]] = (round(float(v), 4),) if not hasattr(v, "__len__") else tuple(
                round(float(c), 3) for c in v)
        out[f"{at.domain.lower()} {at.name}"] = layer
    if me.has_custom_normals:
        out["corner custom normal"] = {ckey[i]: tuple(round(c, 2) for c in me.corner_normals[i].vector)
                                       for i in range(len(me.loops))}
    if ob.vertex_groups:
        names = [g.name for g in ob.vertex_groups]
        out["vertex groups"] = {
            vkey[v.index]: tuple(sorted((names[g.group], round(g.weight, 3)) for g in v.groups))
            for v in me.vertices}
    if me.shape_keys:
        for k in me.shape_keys.key_blocks:
            out["shape key " + k.name] = {vkey[i]: tuple(round(c, 3) for c in d.co)
                                          for i, d in enumerate(k.data)}
    out["#edges"] = {k: () for k in ekey}
    out["#faces"] = {k: () for k in fkey}
    out["#verts"] = {k: () for k in vkey}
    return out, size


def close(a, b, tol=0.011):
    if len(a) != len(b):
        return False
    for x, y in zip(a, b):
        if isinstance(x, tuple):
            if x[0] != y[0] or abs(x[1] - y[1]) > tol:
                return False
        elif abs(x - y) > tol:
            return False
    return True


def compare_data(before, after, caps_keys, border_keys):
    """Elements that are there before and after must have the same values."""
    for name, old in before.items():
        if name.startswith("#"):
            continue
        new = after.get(name)
        if new is None:
            if any(any(v) for v in old.values()):
                problem("DATA LOST", f"layer '{name}' is gone")
            continue
        bad = shared = 0
        for k, v in old.items():
            if k not in new:
                continue
            face_key = k[0] if (isinstance(k, tuple) and k and isinstance(k[0], frozenset)) else k
            if face_key in caps_keys:
                continue
            if name == "corner custom normal" and k[1] in border_keys:
                continue
            shared += 1
            bad += not close(v, new[k])
        if bad:
            problem("DATA CHANGED", f"layer '{name}': {bad} of {shared} unchanged elements have another value")


# ---------------------------------------------------------------------------------------------
# One extrude with all the checks.

def select(ob, pick):
    bm = bmesh.from_edit_mesh(ob.data)
    chosen = pick(bm) if getattr(pick, "whole", False) else {f for f in bm.faces if pick(f)}
    for v in bm.verts:
        v.select_set(False)
    for f in bm.faces:
        f.select_set(False)
    for f in chosen:
        f.select_set(True)
    bm.select_flush_mode()
    bmesh.update_edit_mesh(ob.data)
    return bm, {f for f in bm.faces if f.select}


def extrude(move, solid=True):
    return bpy.ops.mesh.extrude_manifold(MESH_OT_extrude_manifold_region={"use_solid": solid},
                                         TRANSFORM_OT_translate={"value": tuple(move)})


def sample_points(tris, caps, move, count, seed):
    rng = np.random.default_rng(seed)
    lo, hi = tris.min(axis=(0, 1)), tris.max(axis=(0, 1))
    pad = (hi - lo).max() * 0.03
    pts = [rng.uniform(lo - pad, hi + pad, (count, 3))]
    t = caps[rng.integers(0, len(caps), count)]
    w = rng.dirichlet((1, 1, 1), count)
    on_cap = np.einsum('ij,ijk->ik', w, t)
    # Along the sweep, a little before and after it as well.
    pts.append(on_cap + rng.uniform(-0.1, 1.1, (count, 1)) * np.array(move) +
               rng.normal(0, np.linalg.norm(move) * 0.05, (count, 3)))
    return np.concatenate(pts)


def run(build, pick, move, data=False, shape_key=False, normals=False, others="same", mode='FACE',
        prepare=None, points=500, ob=None, seed=0, quiet_sliver=False, tolerance=None, noise=None, flat_flaps=0):
    """Extrude and check. others: what must happen with parts of the mesh that are not connected
    to the selection: "same" (left alone) or "solid" (they are part of the volume)."""
    if ob is None:
        ob = new_object(build)
        if data:
            decorate(ob, shape_key, normals)
        if prepare:
            prepare(ob)
    if ob.mode != 'OBJECT':
        bpy.ops.object.mode_set(mode='OBJECT')
    before, size = snapshot(ob)
    bpy.ops.object.mode_set(mode='EDIT')
    bpy.ops.mesh.select_mode(type=mode)
    bm, caps = select(ob, pick)
    if not caps:
        raise Exception("the case selects nothing")
    move = Vector(move)
    part = connected(caps)
    rest = set(bm.faces) - part

    def key(v):
        return tuple(round(c / size * 2e4) for c in v.co)
    caps_keys = {frozenset(key(v) for v in f.verts) for f in caps}
    border_keys = {key(v) for f in caps for v in f.verts}
    cap_tris = triangles(bm, caps)
    if others == "solid":
        want_tris, rest_tris = plain_extrude(bm, caps, set(bm.faces), move), np.zeros((0, 3, 3))
    else:
        want_tris, rest_tris = plain_extrude(bm, caps, part, move), triangles(bm, rest)
    in_min = min((e.calc_length() for e in bm.edges), default=0)
    points = sample_points(want_tris, cap_tris, move, points, seed)
    raw = winding(want_tris, points)
    # Swept bounds, to know which elements are out of reach of the edit.
    swept = np.concatenate([cap_tris.reshape(-1, 3), cap_tris.reshape(-1, 3) + np.array(move)])
    slo, shi = swept.min(axis=0) - size * 0.01, swept.max(axis=0) + size * 0.01
    n_caps = len(caps)
    del bm, caps, part, rest

    start = time.time()
    result = extrude(move)
    seconds = time.time() - start
    if 'FINISHED' not in result:
        problem("NOT DONE", f"the operator returned {result}")
        return ob
    if seconds > 5:
        problem("SLOW", f"took {seconds:.1f} s")

    bm = bmesh.from_edit_mesh(ob.data)
    if any(not math.isfinite(c) for v in bm.verts for c in v.co):
        problem("NAN", "vertices with invalid coordinates")
        return ob
    # Closed, no loose elements.
    n_open = sum(1 for e in bm.edges if len(e.link_faces) == 1)
    n_wire = sum(1 for e in bm.edges if not e.link_faces) + sum(1 for v in bm.verts if not v.link_edges)
    n_many = sum(1 for e in bm.edges if len(e.link_faces) > 2)
    expect(n_open == 0, "HOLES", f"{n_open} open edges in the result")
    expect(n_wire == 0, "LOOSE", f"{n_wire} loose vertices or edges")
    if n_many:
        notes.append(f"{n_many} edges with more than 2 faces")
    expect(not any(l.name.startswith(".extrude_solid") for l in bm.faces.layers.float_vector),
           "TEMP LAYER", "a temporary attribute is left on the mesh")
    # The volume.
    got = winding(triangles(bm), points)
    clear = (np.abs(raw - np.round(raw)) < 1e-3) & (np.abs(got - np.round(got)) < 1e-3)
    want = (np.round(raw) >= 1).astype(int) + np.round(winding(rest_tris, points)).astype(int)
    got_i = np.round(got).astype(int)
    wrong = clear & (got_i != want)
    n_wrong, n_clear = int(wrong.sum()), int(clear.sum())
    # A point or two can fall within the overlap that the tool adds behind the faces.
    limit = 2 if tolerance is None else int(tolerance * n_clear)
    if n_clear < len(points) * 0.8 and n_open == 0:
        problem("INCONSISTENT", f"only {n_clear} of {len(points)} points are clearly inside or outside")
    if n_wrong > limit:
        i = int(np.argmax(wrong))
        kinds = [(int((wrong & m).sum()), t) for m, t in (
            (got_i < 0, "in inside-out geometry"), (got_i > 1, "in overlapping geometry"),
            ((got_i == 0) & (want > 0), "missing from the volume"),
            ((got_i == 1) & (want <= 0), "inside but should be outside"))]
        problem("WRONG VOLUME", f"{n_wrong} of {n_clear} points: " +
                ", ".join(f"{n} {t}" for n, t in kinds if n) +
                f", e.g. {tuple(round(float(c), 4) for c in points[i])}")
    # Slivers: edges far shorter than anything in the mesh or in the move.
    short = min((e.calc_length() for e in bm.edges), default=1)
    # (Random shapes can really cross close to a vertex: there only what rounding leaves counts.)
    least = min(in_min, move.length) * 0.02 if noise is None else size * noise
    if short < least and not quiet_sliver:
        n = sum(1 for e in bm.edges if e.calc_length() < least)
        problem("SLIVERS", f"{n} tiny edges (shortest {short:.2g}, the shortest before was {in_min:.2g}, "
                f"moved {move.length:.2g})")
    flat = sum(1 for f in bm.faces if f.calc_area() < (size * 1e-6) ** 2)
    expect(flat == 0, "FLAT FACES", f"{flat} faces without area")
    # The new faces stay selected when they still exist.
    if n_caps and raw.max() > 0.5:
        sel = [f for f in bm.faces if f.select]
        tops = winding(want_tris, (cap_tris.mean(axis=1) + np.array(move)) * (1 + 1e-7) +
                       np.array(move.normalized()) * -1e-3 * move.length)
        tops_out = winding(want_tris, cap_tris.mean(axis=1) + np.array(move) * 1.001)
        surface = ((np.round(tops) >= 1) != (np.round(tops_out) >= 1)).any()
        if surface and not sel:
            problem("SELECTION", "the extruded faces are not selected afterwards")
    ob.update_from_editmode()
    bpy.ops.object.mode_set(mode='OBJECT')
    copy = ob.data.copy()
    expect(not copy.validate(verbose=True), "INVALID", "the mesh needed repairs (Mesh.validate)")
    bpy.data.meshes.remove(copy)
    after, _ = snapshot(ob)
    if not ob.data.vertices:
        # Everything was cut away (the volume above says whether that is right).
        return ob
    if max(max(abs(c) for c in v.co) for v in ob.data.vertices) != size:
        after = resnap(ob, size)
    # Out of reach of the edit: nothing may disappear.
    unit = size / 2e4
    for name, what in (("#verts", "vertices"), ("#edges", "edges"), ("#faces", "faces")):
        gone = 0
        for k in before[name]:
            pts = np.array([k] if name == "#verts" else list(k), dtype=float) * unit
            if (pts.max(axis=0) < slo).any() or (pts.min(axis=0) > shi).any():
                gone += not has(after[name], k)
        if gone > flat_flaps:
            problem("FAR CHANGE", f"{gone} {what} away from the edit are gone")
    if data:
        compare_data(before, after, caps_keys, border_keys)
    return ob


def has(keys, k):
    if k in keys:
        return True
    # Positions are rounded: allow one step of difference.
    if isinstance(k, tuple):
        return any((k[0] + x, k[1] + y, k[2] + z) in keys
                   for x in (-1, 0, 1) for y in (-1, 0, 1) for z in (-1, 0, 1))
    arr = sorted(k)
    for other in keys:
        if len(other) == len(k) and all(max(abs(a - b) for a, b in zip(p, q)) <= 1
                                        for p, q in zip(arr, sorted(other))):
            return True
    return False


def resnap(ob, size):
    """Snapshot with the position steps of the mesh before (the extrude can change its size)."""
    me = ob.data
    now = max(max(abs(c) for c in v.co) for v in me.vertices)
    snap, _ = snapshot(ob)
    ratio = now / size
    if abs(ratio - 1) < 1e-9:
        return snap
    # Build again with keys from the old size: positions are read from the mesh, not from the keys.
    vk = [tuple(round(c / size * 2e4) for c in v.co) for v in me.vertices]
    old = [tuple(round(c / now * 2e4) for c in v.co) for v in me.vertices]
    table = dict(zip(old, vk))

    def conv(k):
        if isinstance(k, frozenset):
            return frozenset(table[p] for p in k)
        if isinstance(k[0], frozenset):
            return (conv(k[0]), table[k[1]])
        return table[k]
    return {name: {conv(k): v for k, v in layer.items()} for name, layer in snap.items()}


# ---------------------------------------------------------------------------------------------
# Cases: shapes and directions.

@case
def control_simple_push():
    run(grid_box(2), near((0.66, 0.66, 1)), (0, 0, -0.5))


@case
def control_checker_can_fail():
    """The checks themselves: a plain extrude through the mesh must be reported as wrong."""
    global extrude
    real, extrude = extrude, lambda move: real(move, solid=False)
    try:
        run(grid_box(2), near((1, 0, 0)), (-2.5, 0, 0))
    finally:
        extrude = real
    found = bool(problems)
    problems.clear()
    expect(found, "TEST", "the checker did not notice a wrong result")


@case
def push_exactly_to_far_side():
    run(grid_box(2), near((1, 0, 0)), (-2, 0, 0))


@case
def push_almost_to_far_side():
    run(grid_box(2), near((1, 0, 0)), (-1.9999, 0, 0), quiet_sliver=True)


@case
def push_through_c_shape():
    """Through the first leg, over the gap and into the second."""
    run(prism(C_SHAPE), lambda f: f.normal.y < -0.9 and center(f).y < 0.1, (0, 2.5, 0))


@case
def push_two_faces_behind_each_other():
    """The sweeps of the two faces overlap."""
    run(prism(C_SHAPE), facing(1, -1), (0, 2.5, 0))


@case
def pull_across_gap_into_other_leg():
    run(prism(C_SHAPE), lambda f: f.normal.y > 0.9 and center(f).y < 1.5, (0, 1.5, 0))


@case
def pull_exactly_onto_other_leg():
    run(prism(C_SHAPE), lambda f: f.normal.y > 0.9 and center(f).y < 1.5, (0, 1, 0))


@case
def thin_gap_behind_face():
    """Two legs 0.001 apart; the face over the gap is pushed the other way, 4 units."""
    gap = [(0, 0), (6, 0), (6, 1), (1, 1), (1, 1.001), (6, 1.001), (6, 6), (0, 6)]
    run(prism(gap), lambda f: f.normal.y < -0.9 and 1.0005 < center(f).y < 1.01, (0, 4, 0),
        quiet_sliver=True)


@case
def diagonal_push():
    run(grid_box(2), near((0, 0, 1)), (0.4, 0.3, -0.9))


@case
def diagonal_push_whole_side():
    run(box(), facing(2), (0.5, 0.25, -0.5))


@case
def diagonal_pull_whole_side():
    run(box(), facing(2), (0.5, 0.25, 0.5))


@case
def slide_sideways():
    """A move within the plane of the face: no volume, the mesh must stay as it was."""
    run(grid_box(2), near((0, 0, 1)), (0.3, 0, 0))


@case
def pull_undercut():
    """The sides under the face lean inward."""
    run(prism([(-1, -1), (1, -1), (1, 1), (-1, 1)], scale_top=2.0), facing(2), (0, 0, 1))


@case
def pull_undercut_far():
    run(prism([(-1, -1), (1, -1), (1, 1), (-1, 1)], scale_top=2.0), facing(2), (0, 0, 50))


@case
def push_tapered():
    run(prism([(-1, -1), (1, -1), (1, 1), (-1, 1)], scale_top=0.5), facing(2), (0, 0, -0.5))


@case
def push_whole_side():
    run(grid_box(2), facing(2), (0, 0, -0.5))


@case
def push_whole_side_through():
    """Nothing is left of the box."""
    ob = new_object(box())
    bpy.ops.object.mode_set(mode='EDIT')
    bpy.ops.mesh.select_mode(type='FACE')
    select(ob, facing(2))
    extrude((0, 0, -3))
    bm = bmesh.from_edit_mesh(ob.data)
    expect(len(bm.faces) == 0 or all(e.is_manifold for e in bm.edges), "HOLES", "open leftovers")
    if len(bm.faces):
        problem("WRONG VOLUME", f"{len(bm.faces)} faces are left, volume {bm.calc_volume(signed=True):.3f}")
    bpy.ops.object.mode_set(mode='OBJECT')


# Selections with several directions.

@case
def opposite_faces_same_move():
    """Left and right face moved right: one side is cut, the other one grows."""
    run(box(), lambda f: abs(f.normal.x) > 0.9, (0.5, 0, 0))


@case
def opposite_cells_same_move():
    run(grid_box(2), lambda f: abs(f.normal.x) > 0.9 and abs(center(f).y) < 0.1 and abs(center(f).z) < 0.1,
        (0.5, 0, 0))


@case
def top_and_side_moved_up():
    run(grid_box(2), lambda f: (f.normal.z > 0.9 and center(f).x > 0.5) or (f.normal.x > 0.9 and center(f).z > 0.5),
        (0, 0, 0.5))


@case
def top_and_side_moved_diagonally_in():
    run(box(), lambda f: f.normal.z > 0.9 or f.normal.x > 0.9, (-0.5, 0, -0.5))


@case
def top_and_side_moved_diagonally_out():
    run(box(), lambda f: f.normal.z > 0.9 or f.normal.x > 0.9, (0.5, 0, 0.5))


@case
def two_separate_faces():
    run(grid_box(4), lambda f: f.normal.z > 0.9 and abs(center(f).x) > 0.3 and abs(center(f).y) < 0.1, (0, 0, -0.7))


@case
def checkerboard_push():
    """Faces that touch only at corners."""
    run(grid_box(3), lambda f: f.normal.z > 0.9 and
        (round((center(f).x + 0.75) / 0.5) + round((center(f).y + 0.75) / 0.5)) % 2 == 0, (0, 0, -0.6))


@case
def checkerboard_pull():
    run(grid_box(3), lambda f: f.normal.z > 0.9 and
        (round((center(f).x + 0.75) / 0.5) + round((center(f).y + 0.75) / 0.5)) % 2 == 0, (0, 0, 0.6))


@case
def ring_of_faces_push():
    """A ring round a face that stays: leaves a pillar."""
    run(grid_box(4), lambda f: f.normal.z > 0.9 and 0.1 < max(abs(center(f).x), abs(center(f).y)) < 0.5, (0, 0, -0.6))


@case
def ring_of_faces_through():
    """The middle comes free from the rest."""
    run(grid_box(4), lambda f: f.normal.z > 0.9 and 0.1 < max(abs(center(f).x), abs(center(f).y)) < 0.5, (0, 0, -2.5))


@case
def all_but_one_face():
    run(grid_box(2), lambda f: not (f.normal.z > 0.9 and center(f).length < 1.01), (0, 0, 0.5))


@case
def pull_plain_box_side():
    """The most common use: the whole side of a box, straight out. No new edge may appear below."""
    run(box(), facing(2), (0, 0, 1))


@case
def pull_edge_row():
    run(grid_box(2), lambda f: f.normal.z > 0.9 and center(f).x > 0.5, (0, 0, 1))


# Curved and dense shapes.

@case
def sphere_cap_pull():
    run(uv_sphere(24, 16), lambda f: center(f).z > 0.6, (0, 0, 1))


@case
def sphere_half_pull_sideways():
    run(uv_sphere(24, 16), lambda f: center(f).z > 0.0, (0.8, 0, 0.2))


@case
def sphere_cap_push_through():
    run(uv_sphere(24, 16), lambda f: center(f).z > 0.6, (0, 0, -3))


@case
def torus_side_through_both():
    run(torus(), lambda f: center(f).x > 1.15 and abs(center(f).y) < 0.3, (-3, 0, 0))


@case
def torus_side_across_hole():
    run(torus(), lambda f: 0 < center(f).x < 0.75 and abs(center(f).y) < 0.3 and abs(center(f).z) < 0.2, (-1.8, 0, 0))


@case
def star_ngon_push():
    star = [((1 if i % 2 else 0.4) * math.cos(i * math.pi / 7), (1 if i % 2 else 0.4) * math.sin(i * math.pi / 7))
            for i in range(14)]
    run(prism(star), facing(2), (0, 0, -0.4))


@case
def bent_ngon_push():
    """A face that is not flat."""
    def build(bm):
        box()(bm)
        v = max(bm.verts, key=lambda v: v.co.x + v.co.y + v.co.z)
        v.co.z += 0.4
    run(build, lambda f: f.normal.z > 0.7, (0, 0, -0.6), tolerance=0.02)


@case
def monkey_push():
    """Suzanne, closed first."""
    def build(bm):
        bmesh.ops.create_monkey(bm)
        parts = []
        left = set(bm.faces)
        while left:
            p = connected([next(iter(left))])
            parts.append(p)
            left -= p
        keep = max(parts, key=len)
        bmesh.ops.delete(bm, geom=[f for f in bm.faces if f not in keep], context='FACES')
        bmesh.ops.holes_fill(bm, edges=bm.edges[:], sides=0)
        bmesh.ops.recalc_face_normals(bm, faces=bm.faces[:])
    # Filling leaves one flap without volume, folded flat onto itself. It may go away.
    run(build, near((0, -1, 0.3), 12), (0, 1.0, 0), tolerance=0.02, flat_flaps=2)


@case
def dense_push():
    run(grid_box(80), lambda f: f.normal.z > 0.9 and max(abs(center(f).x), abs(center(f).y)) < 0.5, (0, 0, -1.3),
        points=120)


# Sizes and places.

@case
def tiny_mesh():
    run(grid_box(2, 2e-4), near((0, 0, 1e-4)), (0, 0, -0.5e-4))


@case
def huge_mesh():
    run(grid_box(2, 2e4), near((0, 0, 1e4)), (0, 0, -5e3))


@case
def tiny_move():
    run(grid_box(2), near((0, 0, 1)), (0, 0, -1e-4), quiet_sliver=True)


@case
def far_from_origin():
    def build(bm):
        grid_box(2)(bm)
        bmesh.ops.translate(bm, verts=bm.verts[:], vec=(5000, 3000, 0))
    run(build, near((5000, 3000, 1)), (0, 0, -0.5))


@case
def far_from_origin_small_pull():
    """A building in map coordinates."""
    def build(bm):
        grid_box(2)(bm)
        bmesh.ops.translate(bm, verts=bm.verts[:], vec=(5000, 3000, 0))
    run(build, near((5000, 3000, 1)), (0, 0, 0.05))


@case
def long_thin_wall():
    run(box((0, 0, 0), (50, 0.1, 3)), facing(1), (0, 0.05, 0))


@case
def negative_object_scale():
    run(grid_box(2), near((0, 0, 1)), (0, 0, 0.5),
        prepare=lambda ob: setattr(ob, "matrix_world", Matrix.Identity(4)))
    ob = new_object(grid_box(2), "Mirrored")
    ob.scale = (-1, 2, 0.5)
    bpy.context.view_layer.update()
    bpy.ops.object.mode_set(mode='EDIT')
    bpy.ops.mesh.select_mode(type='FACE')
    select(ob, near((0, 0, 1)))
    extrude((0, 0, -0.25))  # 0.5 in the space of the mesh.
    vol = bmesh.from_edit_mesh(ob.data).calc_volume(signed=True)
    bpy.ops.object.mode_set(mode='OBJECT')
    expect(abs(vol - (8 - (2 / 3) ** 2 * 0.5)) < 1e-3, "WRONG VOLUME", f"mirrored object: volume {vol:.4f}")


@case
def rotated_mesh():
    """The simple pushes and pulls on a box whose mesh is rotated: walls in line with other faces
    no longer have exactly the same coordinates."""
    for deg in (15, 30, 45, 77):
        m = Matrix.Rotation(math.radians(deg), 4, 'Z') @ Matrix.Rotation(math.radians(deg * 0.7), 4, 'X')

        def build(bm):
            grid_box(2)(bm)
            bm.transform(m)
        for at in ((0, 0, 1), (0.667, 0.667, 1)):
            for d in (-0.5, -2.5, 0.5):
                run(build, near(m @ Vector(at)), m.to_3x3() @ Vector((0, 0, d)), points=150)


# Meshes that are not one clean solid.

@case
def inside_out_mesh():
    """All faces point inward: pushing in must still cut."""
    def build(bm):
        grid_box(2)(bm)
        bmesh.ops.reverse_faces(bm, faces=bm.faces[:])
    ob = new_object(build)
    bpy.ops.object.mode_set(mode='EDIT')
    bpy.ops.mesh.select_mode(type='FACE')
    select(ob, near((0, 0, 1)))
    extrude((0, 0, -0.5))
    bm = bmesh.from_edit_mesh(ob.data)
    vol = abs(bm.calc_volume(signed=True))
    want = 8 - (2 / 3) ** 2 * 0.5
    expect(abs(vol - want) < 1e-3, "WRONG VOLUME", f"volume {vol:.4f}, expected {want:.4f}")
    bpy.ops.object.mode_set(mode='OBJECT')


@case
def hollow_push_into_cavity():
    """A box with a closed empty space inside, cut open from outside."""
    def build(bm):
        grid_box(2)(bm)
        add_box(bm, (-0.6, -0.6, -0.6), (0.6, 0.6, 0.6), flip=True)
    run(build, near((0, 0, 1)), (0, 0, -0.8), others="solid")


@case
def pull_into_separate_part():
    """README: pulling merges with any part of the mesh it runs into."""
    def build(bm):
        grid_box(2)(bm)
        add_box(bm, (-0.5, -0.5, 1.5), (0.5, 0.5, 2.5))
    run(build, near((0, 0, 1)), (0, 0, 1.0), others="solid")


@case
def separate_part_left_alone():
    def build(bm):
        grid_box(2)(bm)
        add_box(bm, (3, 3, 3), (4, 4, 4))
    run(build, near((0, 0, 1)), (0, 0, -1.0), data=True)


@case
def selection_on_two_parts():
    def build(bm):
        grid_box(2)(bm)
        add_box(bm, (3, -1, -1), (5, 1, 1))
    run(build, facing(2), (0, 0, 0.5))


@case
def one_part_closed_one_open():
    """Selected faces on a closed and on an open part: the closed one must still be cut."""
    def build(bm):
        grid_box(2)(bm)
        vs = [bm.verts.new(c) for c in ((3, 0, 1), (4, 0, 1), (4, 1, 1), (3, 1, 1))]
        bm.faces.new(vs)
    ob = new_object(build)
    bpy.ops.object.mode_set(mode='EDIT')
    bpy.ops.mesh.select_mode(type='FACE')
    select(ob, lambda f: f.normal.z > 0.9 and (center(f).x > 2 or center(f).length < 1.01))
    extrude((0, 0, -2.5))
    bm = bmesh.from_edit_mesh(ob.data)
    on_box = [v for v in bm.verts if v.co.x < 2]
    low = min(v.co.z for v in on_box)
    expect(low > -1.001, "WRONG VOLUME", "the closed part gets a plain extrude that sticks out below "
           f"(lowest point {low:.2f}, the box ends at -1)")
    bpy.ops.object.mode_set(mode='OBJECT')


@case
def hidden_faces():
    """A closed box with a hidden face away from the selection."""
    def hide(ob):
        ob.data.polygons[0].hide = True
    ob = new_object(grid_box(2))
    bpy.ops.object.mode_set(mode='EDIT')
    bpy.ops.mesh.select_mode(type='FACE')
    bm = bmesh.from_edit_mesh(ob.data)
    min(bm.faces, key=lambda f: center(f).z).hide_set(True)
    select(ob, near((1, 0, 0)))
    extrude((-2.5, 0, 0))
    bm = bmesh.from_edit_mesh(ob.data)
    low = min(v.co.x for v in bm.verts)
    expect(low > -1.001, "WRONG VOLUME", "with one hidden face the solid is given up without a message "
           f"(sticks out to x = {low:.2f}, the box ends at -1)")
    bpy.ops.object.mode_set(mode='OBJECT')


@case
def self_crossing_mesh():
    """Two crossing arms in one connected mesh."""
    def build(bm):
        prism([(0, 0), (4, 0), (4, 1), (1, 1), (1, 3), (0, 3)])(bm)
        for v in bm.verts:
            if v.co.y > 2.9:
                v.co.x += 1.0
                v.co.y = -1.0
    run(build, lambda f: f.normal.x > 0.9 and center(f).x > 3.9, (1, 0, 0), tolerance=0.05, quiet_sliver=True)


@case
def touching_at_a_vertex():
    """Two boxes that share one vertex (closed, but pinched)."""
    def build(bm):
        add_box(bm, (0, 0, 0), (1, 1, 1))
        add_box(bm, (1, 1, 1), (2, 2, 2))
        bmesh.ops.remove_doubles(bm, verts=bm.verts[:], dist=1e-5)
    run(build, lambda f: f.normal.z > 0.9 and center(f).z > 1.5, (0, 0, -0.5))


# Mesh data.

@case
def data_push():
    run(grid_box(4), near((0, 0, 1)), (0, 0, -0.5), data=True)


@case
def data_pull():
    run(grid_box(4), near((0, 0, 1)), (0, 0, 0.5), data=True)


@case
def data_through():
    run(grid_box(4), near((1, 0, 0)), (-2.5, 0, 0), data=True)


@case
def data_exact_solver():
    """Corner-touching faces, the way to the exact solver."""
    run(grid_box(5), lambda f: f.normal.z > 0.9 and
        (abs(center(f).x - 0.167) < 0.1 and abs(center(f).y - 0.167) < 0.1 or
         abs(center(f).x + 0.167) < 0.1 and abs(center(f).y + 0.167) < 0.1), (0, 0, -0.5), data=True)


@case
def data_custom_normals():
    run(grid_box(4), near((0, 0, 1)), (0, 0, -0.5), data=True, normals=True)


@case
def data_shape_keys():
    run(grid_box(4), near((0, 0, 1)), (0, 0, -0.5), data=True, shape_key=True)


@case
def data_shape_keys_with_other_part():
    def build(bm):
        grid_box(4)(bm)
        add_box(bm, (3, 3, 3), (4, 4, 4))
    run(build, near((0, 0, 1)), (0, 0, -0.5), data=True, shape_key=True)


@case
def data_shape_keys_plain_control():
    """The same with Solid off: what Blender itself keeps."""
    global extrude
    real, extrude = extrude, lambda move: real(move, solid=False)
    try:
        run(grid_box(4), near((0, 0, 1)), (0, 0, -0.5), data=True, shape_key=True)
    finally:
        extrude = real


@case
def data_new_walls():
    """New walls take the material of the faces, and get UVs that are not all zero."""
    def prepare(ob):
        for i in range(2):
            ob.data.materials.append(bpy.data.materials.new(f"W{i}"))
        for p in ob.data.polygons:
            p.material_index = int(p.center.z > 0.9)
            p.use_smooth = True
    ob = run(grid_box(2), near((0, 0, 1)), (0, 0, -0.5), prepare=prepare)
    walls = [p for p in ob.data.polygons if max(abs(c) for c in p.center) < 0.9]
    expect(len(walls) == 5, "WRONG VOLUME", f"{len(walls)} new faces instead of 5")
    expect(all(p.material_index == 1 for p in walls), "DATA CHANGED",
           f"materials of the new faces: {[p.material_index for p in walls]}, expected 1")
    expect(all(p.use_smooth for p in walls), "DATA CHANGED", "new faces lose Shade Smooth")


@case
def data_collinear_vertices():
    """Vertices in the middle of straight edges, away from the edit, on n-gons."""
    def build(bm):
        box()(bm)
        low = [e for e in bm.edges if all(v.co.z < 0 for v in e.verts)]
        bmesh.ops.subdivide_edges(bm, edges=low, cuts=3)
        top = [f for f in bm.faces if f.normal.z > 0.9 or f.calc_center_median().z > 0.99]
        bmesh.ops.inset_region(bm, faces=top, thickness=0.5)
    run(build, near((0, 0, 1)), (0, 0, -0.5), data=True)


@case
def loop_cuts_kept():
    """Loop cuts across flat faces, close to the edit, must stay (they carry the model's flow)."""
    ob = new_object(grid_box(4))
    n = len(ob.data.vertices)
    run(None, near((0, 0, 1)), (0, 0, -0.5), ob=ob)
    expect(len(ob.data.vertices) == n + 4, "FAR CHANGE", f"{len(ob.data.vertices)} vertices, expected {n + 4}")


# The tool around it: select modes, cancel, undo, several objects, repeated use, levels.

@case
def vertex_and_edge_select_mode():
    for mode in ('VERT', 'EDGE'):
        run(grid_box(2), near((0, 0, 1)), (0, 0, -0.5), mode=mode)
        run(grid_box(2), near((0, 0, 1)), (0, 0, 0.5), mode=mode)


@case
def extra_edge_selected():
    """A face and, somewhere else, one edge."""
    ob = new_object(grid_box(2))
    bpy.ops.object.mode_set(mode='EDIT')
    bpy.ops.mesh.select_mode(type='EDGE')
    bm, _ = select(ob, near((0, 0, 1)))
    min(bm.edges, key=lambda e: (e.verts[0].co + e.verts[1].co).z).select_set(True)
    bmesh.update_edit_mesh(ob.data)
    extrude((0, 0, -0.5))
    # Only a crash or a broken mesh counts: Blender's own extrude makes a loose wall here too.
    ob.update_from_editmode()
    bpy.ops.object.mode_set(mode='OBJECT')
    expect(not ob.data.copy().validate(), "INVALID", "the mesh needed repairs")


@case
def cancel_then_extrude():
    """Esc during the move leaves the faces extruded in place (as in Blender). Then again."""
    ob = new_object(grid_box(2))
    bpy.ops.object.mode_set(mode='EDIT')
    bpy.ops.mesh.select_mode(type='FACE')
    select(ob, near((0, 0, 1)))
    bpy.ops.mesh.extrude_manifold_region(use_solid=True)
    extrude((0, 0, -0.5))
    bm = bmesh.from_edit_mesh(ob.data)
    n = sum(1 for e in bm.edges if not e.is_manifold)
    vol = bm.calc_volume(signed=True)
    flat = sum(1 for f in bm.faces if f.calc_area() < 1e-9)
    bpy.ops.object.mode_set(mode='OBJECT')
    want = 8 - (2 / 3) ** 2 * 0.5
    expect(n == 0, "HOLES", f"{n} edges with 1 or more than 2 faces")
    expect(abs(vol - want) < 1e-3, "WRONG VOLUME", f"volume {vol:.4f}, expected {want:.4f}")
    expect(flat == 0, "FLAT FACES", f"{flat} faces without area are left")


@case
def zero_move():
    """Confirmed without moving."""
    ob = new_object(grid_box(2))
    n = (len(ob.data.vertices), len(ob.data.edges), len(ob.data.polygons))
    bpy.ops.object.mode_set(mode='EDIT')
    bpy.ops.mesh.select_mode(type='FACE')
    select(ob, near((0, 0, 1)))
    extrude((0, 0, 0))
    bpy.ops.object.mode_set(mode='OBJECT')
    m = (len(ob.data.vertices), len(ob.data.edges), len(ob.data.polygons))
    expect(n == m, "WRONG VOLUME", f"vertices/edges/faces {m} instead of {n}")


@case
def undo_redo():
    ob = new_object(grid_box(2))
    bpy.ops.object.mode_set(mode='EDIT')
    bpy.ops.mesh.select_mode(type='FACE')
    bpy.ops.ed.undo_push(message="start")
    select(ob, near((0, 0, 1)))
    bpy.ops.ed.undo_push(message="selected")

    def count():
        bm = bmesh.from_edit_mesh(bpy.context.object.data)
        return len(bm.verts), len(bm.faces), round(bm.calc_volume(signed=True), 4)
    first = count()
    states = [first]
    for i in range(4):
        extrude((0, 0, -0.3 if i % 2 == 0 else 0.7))
        bpy.ops.ed.undo_push(message=f"extrude {i}")
        states.append(count())
    for want in reversed(states[:-1]):
        bpy.ops.ed.undo()
        expect(count() == want, "UNDO", f"undo gives {count()}, expected {want}")
    for want in states[1:]:
        bpy.ops.ed.redo()
        expect(count() == want, "UNDO", f"redo gives {count()}, expected {want}")
    bpy.ops.object.mode_set(mode='OBJECT')


@case
def several_objects():
    """Two objects in Edit Mode, one closed and one open, plus a linked copy."""
    a, b = new_object(grid_box(2), "A"), new_object(grid_box(2), "B")
    linked = bpy.data.objects.new("C", a.data)
    bpy.context.scene.collection.objects.link(linked)
    b.data.polygons.foreach_set("hide", [False] * len(b.data.polygons))
    activate(a, b, linked)
    bpy.ops.object.mode_set(mode='EDIT')
    bpy.ops.mesh.select_mode(type='FACE')
    for ob in (a, b):
        select(ob, near((0, 0, 1)))
    extrude((0, 0, -0.5))
    want = 8 - (2 / 3) ** 2 * 0.5
    for ob in (a, b):
        vol = bmesh.from_edit_mesh(ob.data).calc_volume(signed=True)
        expect(abs(vol - want) < 1e-3, "WRONG VOLUME", f"{ob.name}: {vol:.4f}, expected {want:.4f}")
    bpy.ops.object.mode_set(mode='OBJECT')


@case
def python_references():
    """BMesh elements that a script still holds must become invalid, not crash."""
    ob = new_object(grid_box(2))
    bpy.ops.object.mode_set(mode='EDIT')
    bpy.ops.mesh.select_mode(type='FACE')
    bm, _ = select(ob, near((0, 0, 1)))
    held = list(bm.verts) + list(bm.edges) + list(bm.faces)
    extrude((0, 0, -0.5))
    for item in held:
        try:
            item.index, item.select, len(item.link_loops if hasattr(item, "link_loops") else item.verts)
        except ReferenceError:
            pass
    try:
        [v.co.copy() for v in bm.verts]
        bm.faces.ensure_lookup_table()
    except ReferenceError:
        pass
    del held, bm
    import gc
    gc.collect()
    extrude((0, 0, -0.1))
    bpy.ops.object.mode_set(mode='OBJECT')


@case
def many_in_a_row():
    """Rooms and steps: 30 extrudes on the same mesh, each checked."""
    rnd = random.Random(4)
    ob = new_object(grid_box(3))
    for i in range(30):
        def pick(bm):
            faces = sorted((f for f in bm.faces if f.calc_area() > 0.02), key=lambda f: center(f)[:])
            f = rnd.choice(faces)
            pick.move = f.normal * rnd.choice((-0.6, -0.35, 0.25, 0.5))
            return {f}
        # The move depends on the face, so find it first.
        bpy.ops.object.mode_set(mode='EDIT')
        bpy.ops.mesh.select_mode(type='FACE')
        bm, chosen = select(ob, whole(pick))
        c, mv = center(next(iter(chosen))), pick.move.copy()
        del bm, chosen
        n = len(problems)
        run(None, near(c), mv, ob=ob, seed=i, points=250)
        if len(problems) > n:
            notes.append(f"first problem at step {i + 1}")
            return


def whole(fn):
    fn.whole = True
    return fn


@case
def in_edit_mode_level():
    """Inside an Edit Mode modifier level: the result must stay after leaving it."""
    ob = new_object(grid_box(2))
    level = ob.modifiers.new("Level", 'EDIT_MODE')
    ob.modifiers.active = level
    activate(ob)
    for move, at in (((0, 0, -0.5), (0, 0, 1)), ((-2.5, 0, 0), (1, 0, -0.67))):
        bpy.ops.object.edit_mode_level_edit(modifier="Level")
        bpy.ops.mesh.select_mode(type='FACE')
        select(ob, near(at))
        extrude(move)
        bm = bmesh.from_edit_mesh(ob.data)
        inside = (round(bm.calc_volume(signed=True), 4), len(bm.faces))
        bpy.ops.object.edit_mode_tab()
        dg = bpy.context.evaluated_depsgraph_get()
        dg.update()
        me = ob.evaluated_get(dg).to_mesh()
        bm = bmesh.new()
        bm.from_mesh(me)
        n = sum(1 for e in bm.edges if not e.is_manifold)
        out = (round(bm.calc_volume(signed=True), 4), len(bm.faces))
        bm.free()
        expect(inside == out and n == 0, "LEVEL",
               f"volume and faces while editing {inside}, after leaving {out}, open edges {n}")


# ---------------------------------------------------------------------------------------------
# Random meshes.

def fuzz(seed):
    rnd = random.Random(seed)
    kind = rnd.choice(("grid", "sphere", "torus", "prism", "noise", "bevel", "stairs"))
    scale = rnd.choice((1, 1, 1, 0.01, 100))

    def build(bm):
        if kind in ("grid", "noise"):
            grid_box(rnd.randint(1, 5))(bm)
        elif kind == "sphere":
            uv_sphere(rnd.randint(6, 24), rnd.randint(4, 14))(bm)
        elif kind == "torus":
            torus(rnd.randint(5, 24), rnd.randint(4, 12))(bm)
        elif kind == "prism":
            n = rnd.randint(3, 11)
            prism([(rnd.uniform(0.4, 1.2) * math.cos(2 * math.pi * i / n),
                    rnd.uniform(0.4, 1.2) * math.sin(2 * math.pi * i / n)) for i in range(n)],
                  0, rnd.uniform(0.3, 2), rnd.uniform(0.6, 1.5))(bm)
            # Leaning quads are not flat: use triangles so the solid is exactly defined.
            bmesh.ops.triangulate(bm, faces=bm.faces[:])
        elif kind == "bevel":
            box()(bm)
            bmesh.ops.bevel(bm, geom=bm.edges[:], offset=rnd.uniform(0.05, 0.4), segments=rnd.randint(1, 4),
                            affect='EDGES', profile=0.5)
        else:
            n = rnd.randint(2, 6)
            outline = [(n, 0), (n, n)]
            for i in range(n):
                outline += [(n - i - 1, n - i), (n - i - 1, n - i - 1)][:2]
            outline = [(0, 0), (n, 0)]
            for i in range(n):
                outline += [(n - i, i + 1), (n - i - 1, i + 1)]
            prism([(x / n * 2 - 1, y / n * 2 - 1) for x, y in outline[:-1]], -0.5, 0.5)(bm)
        if kind == "noise":
            for v in bm.verts:
                v.co += Vector([rnd.uniform(-0.08, 0.08) for _ in range(3)])
            bmesh.ops.triangulate(bm, faces=bm.faces[:])
        rot = Matrix.Rotation(rnd.uniform(0, 6.28), 4, 'X') @ Matrix.Rotation(rnd.uniform(0, 6.28), 4, 'Z') \
            if rnd.random() < 0.5 else Matrix.Identity(4)
        bm.transform(rot @ Matrix.Scale(scale, 4))
        bm.normal_update()

    info = {}

    @whole
    def pick(bm):
        bm.faces.ensure_lookup_table()
        start = bm.faces[rnd.randrange(len(bm.faces))]
        chosen, size = [start], rnd.choice((1, 1, 2, 4, 9))
        while len(chosen) < size:
            ring = [g for f in chosen for e in f.edges for g in e.link_faces if g not in chosen and
                    g.normal.dot(start.normal) > 0.3]
            if not ring:
                break
            chosen.append(rnd.choice(ring))
        info["n"] = start.normal.copy()
        info["i"] = [f.index for f in chosen]
        return set(chosen)
    ob = new_object(build)
    bpy.ops.object.mode_set(mode='EDIT')
    bpy.ops.mesh.select_mode(type='FACE')
    bm, chosen = select(ob, pick)
    if any(e.link_faces[0].normal.dot(e.link_faces[1].normal) < -0.9999 for e in bm.edges):
        # The random shape is folded flat onto itself somewhere: no clear inside.
        bpy.ops.object.mode_set(mode='OBJECT')
        return
    n, index = info["n"], set(info["i"])
    del bm, chosen
    d = n * rnd.choice((-3, -1.5, -0.7, -0.2, 0.2, 0.7, 2)) * scale
    if rnd.random() < 0.3:
        d += Vector([rnd.uniform(-0.3, 0.3) for _ in range(3)]) * scale
    print(f"FUZZ {seed} {kind} faces={len(index)} move={tuple(round(c, 4) for c in d)} scale={scale} dir={'in' if d.dot(n) < 0 else 'out'}", flush=True)
    run(None, lambda f: f.index in index, d, ob=ob, seed=seed, points=250, noise=1.5e-5)


# ---------------------------------------------------------------------------------------------

def reset():
    problems.clear()
    notes.clear()
    bpy.ops.wm.read_factory_settings(use_empty=True)


def run_case(name, fn):
    reset()
    print(f"CASE {name}", flush=True)
    try:
        fn()
    except Exception as ex:
        import traceback
        traceback.print_exc()
        problem("ERROR", f"{type(ex).__name__}: {ex}")
    for kind, text in problems:
        print(f"  FAIL  {name}: {kind}: {text}")
    for text in notes:
        print(f"  note  {name}: {text}")
    if not problems:
        print(f"  ok    {name}")
    sys.stdout.flush()
    return not problems


def main():
    argv = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
    if argv[:1] == ["--list"]:
        print("\n".join("NAME " + n for n in CASES))
        return 0
    if argv[:1] == ["--fuzz"]:
        first, count, limit = int(argv[1]), int(argv[2]), float(argv[3])
        end, bad, done = time.time() + limit, 0, 0
        for seed in range(first, first + count):
            if time.time() > end:
                break
            done += 1
            bad += not run_case(f"seed {seed}", lambda: fuzz(seed))
        print(f"RESULT: {bad} of {done} random cases FAILED")
        return 1 if bad else 0
    names = [argv[1]] if argv[:1] == ["--case"] else list(CASES)
    bad = [n for n in names if not run_case(n, CASES[n])]
    print()
    print("RESULT:", "ALL PASSED" if not bad else f"{len(bad)} of {len(names)} FAILED")
    return 1 if bad else 0


sys.exit(main())
