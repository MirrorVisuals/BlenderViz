# SPDX-License-Identifier: GPL-2.0-or-later
"""
Ivy - draw a stroke over walls, fences or trees and ivy grows from it.

The stroke is the main vine: it follows the surfaces under the stroke. Side branches grow from it
by simple rules: they keep going, climb, cling to the nearest surface, slide along what they run
into and hang down where there is nothing to hold. Leaves (three to five lobed, as ivy leaves)
sit along the stems and face away from the surface.

The ivy is one mesh object (stems and leaves, two materials). Its strokes are kept on the object,
so changing a setting grows it again with the same strokes; Draw Ivy adds more strokes.
"""

import array
import math
import random

import bpy
import gpu
from bpy.props import (BoolProperty, EnumProperty, FloatProperty, FloatVectorProperty,
                       IntProperty, PointerProperty)
from bpy.types import Operator, PropertyGroup
from bpy_extras import view3d_utils
from gpu_extras.batch import batch_for_shader
from mathutils import Matrix, Vector
from mathutils.bvhtree import BVHTree

UP = Vector((0.0, 0.0, 1.0))


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

def _regrow(self, context):
    ob = self.id_data
    if isinstance(ob, bpy.types.Object) and ob.ivy.is_ivy and ob.ivy.live:
        grow(ob, context.evaluated_depsgraph_get() if context else None)


def _mesh_poll(_self, ob):
    return ob.type == 'MESH' and not ob.ivy.is_ivy


LEAF_SHAPES = [
    ('IVY', "Ivy", "Three and five lobed leaves"),
    ('HEART', "Heart", "Heart-shaped leaves with a pointed tip"),
    ('ROUND', "Round", "Round leaves"),
    ('LONG', "Long", "Narrow, pointed leaves"),
    ('CUSTOM', "Object", "Your own leaf: a mesh object, its +Y along the leaf, +Z its front, "
                         "the origin where it joins the stem"),
]
FRUITS = [
    ('NONE', "None", ""),
    ('FLOWERS', "Flowers", "Five-petal flowers facing out"),
    ('GRAPES', "Grapes", "Bunches hanging straight down"),
    ('BERRIES', "Berries", "Small round clusters of berries"),
    ('CUSTOM', "Object", "Your own flower or fruit: a mesh object, hanging from its origin along "
                         "its -Z (or facing out along +Z when Hang Down is off)"),
]


class IvySettings(PropertyGroup):
    is_ivy: BoolProperty(default=False, options={'HIDDEN'})
    live: BoolProperty(name="Live Update", default=True,
                       description="Grow the ivy again when a setting changes")
    seed: IntProperty(name="Seed", default=0, update=_regrow)
    length: FloatProperty(name="Branch Length", default=1.2, min=0.0, soft_max=6.0, unit='LENGTH',
                          description="How far the side branches grow from the vine", update=_regrow)
    branches: FloatProperty(name="Branches", default=4.0, min=0.0, soft_max=20.0,
                            description="Side branches per meter of vine", update=_regrow)
    sub_branches: FloatProperty(name="Sub-Branches", default=0.35, min=0.0, max=1.0,
                                description="How often branches split again", update=_regrow)
    climb: FloatProperty(name="Climb", default=0.45, min=0.0, max=1.0, subtype='FACTOR',
                         description="How much the branches grow upwards", update=_regrow)
    cling: FloatProperty(name="Cling", default=0.7, min=0.0, max=1.0, subtype='FACTOR',
                         description="How strongly the branches hold to the nearest surface",
                         update=_regrow)
    wander: FloatProperty(name="Wander", default=0.35, min=0.0, max=1.0, subtype='FACTOR',
                          description="Random turns of the stems", update=_regrow)
    gravity: FloatProperty(name="Gravity", default=0.0, min=0.0, max=1.0, subtype='FACTOR',
                           description="Pulls every branch down, also where it holds to a surface: "
                                       "high values make the ivy hang like a curtain",
                           update=_regrow)
    hang: FloatProperty(name="Hang", default=0.6, min=0.0, max=1.0, subtype='FACTOR',
                        description="How much branches hang down where nothing holds them "
                                    "(over edges, in the air)",
                        update=_regrow)
    stem_radius: FloatProperty(name="Stem Thickness", default=0.008, min=0.0005, soft_max=0.05,
                               unit='LENGTH', update=_regrow)
    stem_color: FloatVectorProperty(name="Stem Color", subtype='COLOR', size=3, min=0.0, max=1.0,
                                    default=(0.09, 0.055, 0.03), update=_regrow)
    leaves: BoolProperty(name="Leaves", default=True, update=_regrow)
    leaf_shape: EnumProperty(name="Leaf", items=LEAF_SHAPES, default='IVY', update=_regrow)
    leaf_object: PointerProperty(name="Leaf Object", type=bpy.types.Object, poll=_mesh_poll,
                                 update=_regrow,
                                 description="Mesh used as the leaf (its largest side becomes "
                                             "the leaf size)")
    leaf_size: FloatProperty(name="Leaf Size", default=0.06, min=0.005, soft_max=0.3, unit='LENGTH',
                             update=_regrow)
    leaf_density: FloatProperty(name="Leaf Density", default=30.0, min=0.0, soft_max=120.0,
                                description="Leaves per meter of stem", update=_regrow)
    leaf_random: FloatProperty(name="Size Random", default=0.4, min=0.0, max=1.0, subtype='FACTOR',
                               update=_regrow)
    leaf_color_a: FloatVectorProperty(name="Leaf Color A", subtype='COLOR', size=3, min=0.0, max=1.0,
                                      default=(0.012, 0.045, 0.008), update=_regrow)
    leaf_color_b: FloatVectorProperty(name="Leaf Color B", subtype='COLOR', size=3, min=0.0, max=1.0,
                                      default=(0.05, 0.11, 0.018), update=_regrow,
                                      description="Each leaf gets a random color between A and B")
    fruit: EnumProperty(name="Flowers & Fruit", items=FRUITS, default='NONE', update=_regrow)
    fruit_object: PointerProperty(name="Object", type=bpy.types.Object, poll=_mesh_poll,
                                  update=_regrow)
    fruit_hang: BoolProperty(name="Hang Down", default=True, update=_regrow,
                             description="The object hangs from the stem; off: it faces out")
    fruit_density: FloatProperty(name="Density", default=2.0, min=0.0, soft_max=30.0,
                                 description="Per meter of stem", update=_regrow)
    fruit_size: FloatProperty(name="Size", default=0.12, min=0.005, soft_max=0.5, unit='LENGTH',
                              update=_regrow)
    fruit_color: FloatVectorProperty(name="Color", subtype='COLOR', size=3, min=0.0, max=1.0,
                                     default=(0.16, 0.03, 0.12), update=_regrow)
    step: FloatProperty(name="Detail", default=0.025, min=0.005, soft_max=0.1, unit='LENGTH',
                        description="Length of the stem segments (smaller: smoother, heavier)",
                        update=_regrow)


# ---------------------------------------------------------------------------
# Surfaces
# ---------------------------------------------------------------------------

# Geometry of the objects ivy grows on, in world space, kept until the object changes or moves;
# and the combined tree of each ivy, kept while none of its objects change. Changing a setting
# of an ivy then grows it again without reading the scene again.
_GEOMETRY = {}
_TREES = {}


def _matrix_key(m):
    return tuple(round(v, 6) for row in m for v in row)


def _shape_key(me):
    """Changes when the mesh does: its address and size stay the same when its vertices move."""
    co = array.array('f', bytes(12 * len(me.vertices)))
    me.vertices.foreach_get("co", co)
    corners = array.array('i', bytes(4 * len(me.loops)))
    me.loops.foreach_get("vertex_index", corners)
    return len(me.vertices), len(me.polygons), hash(co.tobytes()), hash(corners.tobytes())


class Surfaces:
    """The meshes the ivy grows on, near its strokes, in one BVH (world space)."""

    def __init__(self, depsgraph, center, radius, skip=(), cache=None):
        depsgraph = depsgraph or bpy.context.evaluated_depsgraph_get()
        found = []
        for ev in depsgraph.objects:
            ob = ev.original
            if ev.type != 'MESH' or ob in skip or ob.ivy.is_ivy:
                continue
            corners = [ev.matrix_world @ Vector(c) for c in ev.bound_box]
            lo = Vector([min(c[i] for c in corners) for i in range(3)])
            hi = Vector([max(c[i] for c in corners) for i in range(3)])
            nearest = Vector([min(max(center[i], lo[i]), hi[i]) for i in range(3)])
            if (nearest - center).length > radius:
                continue
            key = (ob.name, _shape_key(ev.data), _matrix_key(ev.matrix_world))
            found.append((key, ev))
        tree_key = tuple(k for k, _ev in found)
        if cache is not None and cache in _TREES and _TREES[cache][0] == tree_key:
            self.bvh = _TREES[cache][1]
            return
        verts, polys = [], []
        for key, ev in found:
            geo = _GEOMETRY.get(key)
            if geo is None:
                try:
                    me = ev.to_mesh()
                except RuntimeError:
                    continue
                mw = ev.matrix_world
                geo = ([mw @ v.co for v in me.vertices], [tuple(p.vertices) for p in me.polygons])
                ev.to_mesh_clear()
                # One entry per object: drop what it was before it changed.
                for old in [k for k in _GEOMETRY if k[0] == key[0]]:
                    del _GEOMETRY[old]
                _GEOMETRY[key] = geo
            base = len(verts)
            verts.extend(geo[0])
            polys.extend([base + i for i in poly] for poly in geo[1])
        self.bvh = BVHTree.FromPolygons(verts, polys, all_triangles=False) if polys else None
        if cache is not None:
            _TREES[cache] = (tree_key, self.bvh)

    def nearest(self, p, dist):
        if self.bvh is None:
            return None, None, None
        loc, normal, _i, d = self.bvh.find_nearest(p, dist)
        return loc, normal, d

    def ray(self, p, direction, dist):
        if self.bvh is None:
            return None, None
        loc, normal, _i, _d = self.bvh.ray_cast(p, direction, dist)
        return loc, normal


# ---------------------------------------------------------------------------
# Growth
# ---------------------------------------------------------------------------

def strokes_of(ob):
    """[[(point, normal)]] in world space; the object keeps them in its own space, so moving the
    ivy moves its strokes."""
    out = []
    mw = ob.matrix_world
    rot = mw.to_3x3()
    for flat in ob.get("ivy_strokes", []):
        flat = list(flat)
        pts = []
        for i in range(0, len(flat) - 5, 6):
            pts.append((mw @ Vector(flat[i:i + 3]), (rot @ Vector(flat[i + 3:i + 6])).normalized()))
        if len(pts) >= 2:
            out.append(pts)
    return out


def add_stroke(ob, points):
    """Keep a stroke (world points and normals) on the ivy object, in its space."""
    inv = ob.matrix_world.inverted_safe()
    rot = inv.to_3x3()
    flat = []
    for p, n in points:
        p, n = inv @ p, (rot @ n).normalized()
        flat.extend((p.x, p.y, p.z, n.x, n.y, n.z))
    strokes = [list(s) for s in ob.get("ivy_strokes", [])]
    strokes.append(flat)
    ob["ivy_strokes"] = strokes


def _resample(points, step):
    """Points every step along a polyline of (point, normal)."""
    out = [points[0]]
    carry = 0.0
    for (a, na), (b, nb) in zip(points, points[1:]):
        seg = (b - a).length
        if seg < 1e-9:
            continue
        t = step - carry
        while t <= seg:
            f = t / seg
            out.append((a.lerp(b, f), na.lerp(nb, f).normalized()))
            t += step
        carry = seg - (t - step)
    return out


class Stem:
    __slots__ = ("points", "normals", "radius", "depth")

    def __init__(self, radius, depth):
        self.points, self.normals, self.radius, self.depth = [], [], radius, depth


def _random_unit(rng):
    v = Vector((rng.gauss(0, 1), rng.gauss(0, 1), rng.gauss(0, 1)))
    return v.normalized() if v.length > 1e-9 else UP.copy()


def grow_stems(settings, strokes, surfaces):
    s = settings
    rng = random.Random(s.seed)
    step = max(s.step, 0.002)
    offset = s.stem_radius * 1.3
    reach = max(0.25, s.length * 0.25)  # Within this distance a stem holds to a surface.
    stems = []

    # The vines: the strokes, on the surfaces.
    vines = []
    for stroke in strokes:
        vine = Stem(s.stem_radius, 0)
        phase = rng.random() * 100.0
        for k, (p, n) in enumerate(_resample(stroke, step)):
            loc, normal, _d = surfaces.nearest(p, 0.5)
            if loc is not None:
                n = normal if normal.dot(n) >= 0 else -normal
                p = loc
            wiggle = math.sin(phase + k * step * 9.0) * 0.4 + math.sin(phase * 1.7 + k * step * 23.0) * 0.2
            side = n.cross(UP)
            side = side.normalized() if side.length > 1e-6 else Vector((1, 0, 0))
            vine.points.append(p + n * offset + side * wiggle * s.stem_radius * 3.0)
            vine.normals.append(n)
        if len(vine.points) >= 2:
            vines.append(vine)
            stems.append(vine)

    def branch(start, direction, normal, length, radius, depth):
        stem = Stem(radius, depth)
        pos, d = start.copy(), direction.normalized()
        stem.points.append(pos.copy())
        stem.normals.append(normal.copy())
        n = normal.copy()
        travelled = 0.0
        children = []
        while travelled < length:
            loc, near_n, dist = surfaces.nearest(pos, reach)
            attached = loc is not None
            over_edge = False
            if attached:
                away = pos - loc
                # Past the edge of the face it holds: beside the surface rather than above it.
                over_edge = away.length > offset * 2.0 and abs(away.normalized().dot(near_n)) < 0.6
                n = near_n if near_n.dot(away) >= 0 else -near_n
                toward = (loc + n * offset) - pos
                pull = toward.normalized() * min(1.0, toward.length / (step * 2.0)) if toward.length > 1e-9 else Vector()
                if over_edge:
                    pull *= 0.3
            else:
                pull = Vector()
            new = d * 1.0 + _random_unit(rng) * s.wander * 0.8 + pull * s.cling * 1.2
            if attached and not over_edge:
                # Climb: upwards along the surface.
                up_on = UP - n * UP.dot(n)
                if up_on.length > 1e-6:
                    new += up_on.normalized() * s.climb * 0.6
            else:
                new += Vector((0, 0, -1)) * s.hang * (0.9 if over_edge else 0.7)
            new += Vector((0, 0, -1)) * s.gravity * 1.2
            new = new.normalized() if new.length > 1e-9 else d
            nxt = pos + new * step
            hit, hit_n = surfaces.ray(pos, new, step + offset)
            if hit is not None:
                # Slide along what it runs into.
                hit_n = hit_n if hit_n.dot(new) < 0 else -hit_n
                slide = new - hit_n * new.dot(hit_n)
                slide = slide.normalized() if slide.length > 1e-6 else _random_unit(rng)
                nxt = hit + hit_n * offset + slide * step * 0.5
                new = slide
                n = hit_n
            d = new
            pos = nxt
            travelled += step
            stem.points.append(pos.copy())
            stem.normals.append(n.copy())
            if depth < 3 and rng.random() < s.sub_branches * step * 3.0:
                children.append((pos.copy(), (d + _random_unit(rng) * 0.9).normalized(), n.copy(),
                                 (length - travelled) * 0.7, radius * 0.7, depth + 1))
            if len(stem.points) > 4000:
                break
        if len(stem.points) >= 2:
            stems.append(stem)
        for c in children:
            branch(*c)

    for vine in vines:
        total = (len(vine.points) - 1) * step
        count = int(total * s.branches + rng.random())
        for _ in range(count):
            i = rng.randrange(len(vine.points))
            n = vine.normals[i]
            tangent = vine.points[min(i + 1, len(vine.points) - 1)] - vine.points[max(i - 1, 0)]
            tangent = tangent.normalized() if tangent.length > 1e-9 else UP
            side = n.cross(tangent).normalized() * (1 if rng.random() < 0.5 else -1)
            d = (side * 0.8 + tangent * rng.uniform(-0.6, 0.6) + UP * s.climb).normalized()
            length = s.length * rng.uniform(0.5, 1.0)
            branch(vine.points[i], d, n, length, s.stem_radius * 0.7, 1)
    return stems


# ---------------------------------------------------------------------------
# Mesh
# ---------------------------------------------------------------------------

def _outline_lobed(lobes):
    """Ivy leaf: lobes at the tip and evenly to both sides, a notch at the base."""
    pts = []
    n = 16
    for k in range(n + 1):
        a = math.pi * k / n  # From the right of the base, round the tip, to the left.
        lobe = abs(math.cos((a - math.pi / 2) * (lobes - 1))) ** 1.5
        r = 0.6 + 0.4 * lobe
        pts.append(Vector((math.cos(a) * r * 0.6, math.sin(a) * r * 0.9 + 0.05, 0.0)))
    pts.append(Vector((0.0, 0.12, 0.0)))
    return pts, Vector((0.0, 0.45, 0.0))


def _outline_profile(width, notch=0.0, n=10):
    """A leaf from its half width along the midrib (t from base 0 to tip 1)."""
    right = [Vector((width(t), t, 0.0)) for t in (k / n for k in range(1, n))]
    pts = [Vector((0.0, notch, 0.0))] + right + [Vector((0.0, 1.0, 0.0))] + \
        [Vector((-p.x, p.y, 0.0)) for p in reversed(right)]
    return pts, Vector((0.0, 0.42, 0.0))


LEAF_OUTLINES = {
    'IVY': [_outline_lobed(3), _outline_lobed(5)],
    'HEART': [_outline_profile(lambda t: 0.5 * math.sin(math.pi * (0.18 + 0.82 * t)) ** 0.7 *
                                (1.0 - t) ** 0.3, notch=0.1)],
    'ROUND': [_outline_profile(lambda t: 0.46 * math.sin(math.pi * t) ** 0.75)],
    'LONG': [_outline_profile(lambda t: 0.17 * math.sin(math.pi * t ** 0.75) ** 0.9)],
}


def _sphere(radius, seg=8, rings=5):
    """A small UV sphere: (verts, faces) around the origin."""
    verts = [Vector((0, 0, radius))]
    for r in range(1, rings):
        phi = math.pi * r / rings
        for k in range(seg):
            th = math.tau * k / seg
            verts.append(Vector((math.sin(phi) * math.cos(th), math.sin(phi) * math.sin(th),
                                 math.cos(phi))) * radius)
    verts.append(Vector((0, 0, -radius)))
    faces = [(0, 1 + k, 1 + (k + 1) % seg) for k in range(seg)]
    for r in range(rings - 2):
        a, b = 1 + r * seg, 1 + (r + 1) * seg
        faces += [(a + k, b + k, b + (k + 1) % seg, a + (k + 1) % seg) for k in range(seg)]
    last = len(verts) - 1
    a = 1 + (rings - 2) * seg
    faces += [(a + k, last, a + (k + 1) % seg) for k in range(seg)]
    return verts, faces


_SPHERE = _sphere(1.0, 7, 4)
_SPHERE_SMALL = _sphere(1.0, 6, 4)


def _object_geometry(ob, depsgraph):
    """(verts, faces, material indices, material list) of a mesh object, scaled so that its largest
    side is 1 (around its origin)."""
    if ob is None:
        return None
    def read(me):
        return ([v.co.copy() for v in me.vertices], [tuple(p.vertices) for p in me.polygons],
                [p.material_index for p in me.polygons])

    verts, faces, mats = [], [], []
    try:
        ev = ob.evaluated_get(depsgraph) if depsgraph else ob
        me = ev.to_mesh()
        verts, faces, mats = read(me)
        ev.to_mesh_clear()
    except (RuntimeError, ReferenceError):
        pass
    if not faces:
        # Not evaluated yet (just added, or hidden): its mesh without modifiers.
        verts, faces, mats = read(ob.data)
    materials = [slot.material for slot in ob.material_slots]
    if not verts or not faces:
        return None
    # An index without a slot of its own would land on the next materials of the ivy.
    mats = [min(m, max(len(materials) - 1, 0)) for m in mats]
    size = max(max(v[i] for v in verts) - min(v[i] for v in verts) for i in range(3)) or 1.0
    verts = [v / size for v in verts]
    return verts, faces, mats, materials


# Material slots: the ivy's own, then those of a custom leaf and a custom flower or fruit.
SLOT_STEM, SLOT_LEAF, SLOT_PETAL, SLOT_FRUIT, SLOT_CENTER = range(5)


def _flat(vs):
    return [x for v in vs for x in (v[0], v[1], v[2])]


def _set_attribute(me, name, prop, buf, fallback):
    """Write a mesh attribute in one go (much faster than through vertices / loops)."""
    attr = me.attributes.get(name)
    if attr is None:
        fallback(buf)
    else:
        attr.data.foreach_set(prop, buf)


def build_mesh(me, settings, stems, rng, to_local=None, depsgraph=None):
    """The ivy's geometry (stems, leaves, flowers or fruit), made in C++ (`_viz_ivy`, the same random
    numbers in the same order as the Python version had) and written into the mesh from flat buffers."""
    import _viz_ivy
    s = settings
    materials = _ivy_materials()
    custom_leaf = _object_geometry(s.leaf_object, depsgraph) if s.leaf_shape == 'CUSTOM' else None
    custom_fruit = _object_geometry(s.fruit_object, depsgraph) if s.fruit == 'CUSTOM' else None
    leaf_base = len(materials)
    if custom_leaf:
        materials += custom_leaf[3] or [materials[SLOT_LEAF]]
    fruit_base = len(materials)
    if custom_fruit:
        materials += custom_fruit[3] or [materials[SLOT_FRUIT]]

    def geometry(g):
        return (_flat(g[0]), [list(f) for f in g[1]], list(g[2])) if g else None

    outlines = LEAF_OUTLINES.get(s.leaf_shape) or LEAF_OUTLINES['IVY']
    desc = {"stems": [(_flat(st.points), _flat(st.normals), st.radius, st.depth) for st in stems],
            "stem_color": tuple(s.stem_color), "leaf_color_a": tuple(s.leaf_color_a),
            "leaf_color_b": tuple(s.leaf_color_b), "fruit_color": tuple(s.fruit_color),
            "leaves": float(bool(s.leaves)), "fruit_hang": float(bool(s.fruit_hang)),
            "leaf_density": s.leaf_density, "leaf_size": s.leaf_size, "leaf_random": s.leaf_random,
            "stem_radius": s.stem_radius, "fruit_density": s.fruit_density, "fruit_size": s.fruit_size,
            "fruit": s.fruit, "leaf_base": float(leaf_base), "fruit_base": float(fruit_base),
            "outlines": [(_flat(o), tuple(c)) for o, c in outlines],
            "sphere": (_flat(_SPHERE[0]), [list(f) for f in _SPHERE[1]], [0] * len(_SPHERE[1])),
            "sphere_small": (_flat(_SPHERE_SMALL[0]), [list(f) for f in _SPHERE_SMALL[1]],
                             [0] * len(_SPHERE_SMALL[1])),
            "custom_leaf": geometry(custom_leaf), "custom_fruit": geometry(custom_fruit),
            "to_local": [x for col in to_local.col for x in col] if to_local is not None else None}
    co, loop_start, corners, mats, rand, colors = _viz_ivy.build(desc, rng)

    me.clear_geometry()
    me.materials.clear()
    for m in materials:
        me.materials.append(m)
    nv, nl, n = len(co) // 12, len(corners) // 4, len(loop_start) // 4
    me.vertices.add(nv)
    me.loops.add(nl)
    me.polygons.add(n)
    _set_attribute(me, "position", "vector", array.array('f', co), lambda b: me.vertices.foreach_set("co", b))
    if n:
        me.polygons.foreach_set("loop_start", array.array('i', loop_start))
        _set_attribute(me, ".corner_vert", "value", array.array('i', corners),
                       lambda b: me.loops.foreach_set("vertex_index", b))
        me.update(calc_edges=True)
        mi = me.attributes.get("material_index") or me.attributes.new("material_index", 'INT', 'FACE')
        mi.data.foreach_set("value", array.array('i', mats))
        me.shade_smooth()
    attr = me.attributes.get("ivy_random") or me.attributes.new("ivy_random", 'FLOAT', 'FACE')
    col = me.attributes.get("ivy_color") or me.attributes.new("ivy_color", 'FLOAT_COLOR', 'FACE')
    if n:
        attr.data.foreach_set("value", array.array('f', rand))
        col.data.foreach_set("color", array.array('f', colors))
    me.update()


def _ivy_materials():
    """Stem, leaf, petal, fruit and flower center materials, all colored by the ivy's ivy_color
    face attribute (so each ivy has its own colors), shared by every ivy."""
    specs = [("Ivy Stem", 0.85, 0.0, (0.09, 0.055, 0.03)),
             ("Ivy Leaf", 0.45, 0.15, (0.03, 0.08, 0.012)),
             ("Ivy Petal", 0.5, 0.0, (0.8, 0.8, 0.8)),
             ("Ivy Fruit", 0.25, 0.3, (0.16, 0.03, 0.12)),
             ("Ivy Flower Center", 0.6, 0.0, (0.8, 0.55, 0.05))]
    out = []
    for name, rough, coat, viewport in specs:
        mat = bpy.data.materials.get(name)
        if mat is None or mat.get("ivy_version", 0) < 2:
            mat = mat or bpy.data.materials.new(name)
            mat["ivy_version"] = 2
            nt = mat.node_tree
            for node in [n for n in nt.nodes if n.type == 'ATTRIBUTE' or n.type == 'VALTORGB']:
                nt.nodes.remove(node)
            bsdf = nt.nodes.get("Principled BSDF")
            attr = nt.nodes.new("ShaderNodeAttribute")
            attr.attribute_type = 'GEOMETRY'
            attr.attribute_name = "ivy_color"
            attr.location = (-300, 200)
            if bsdf:
                nt.links.new(attr.outputs["Color"], bsdf.inputs["Base Color"])
                bsdf.inputs["Roughness"].default_value = rough
                if "Coat Weight" in bsdf.inputs:
                    bsdf.inputs["Coat Weight"].default_value = coat
            mat.diffuse_color = viewport + (1.0,)
            mat.use_backface_culling = False
        out.append(mat)
    return out


def grow(ob, depsgraph=None):
    """Grow the ivy object again from its strokes and settings."""
    strokes = strokes_of(ob)
    me = ob.data
    if not strokes:
        me.clear_geometry()
        ob["ivy_stems"] = 0
        return 0
    depsgraph = depsgraph or bpy.context.evaluated_depsgraph_get()
    pts = [p for st in strokes for p, _n in st]
    center = sum(pts, Vector()) / len(pts)
    radius = max((p - center).length for p in pts) + ob.ivy.length * 1.5 + 1.0
    surfaces = Surfaces(depsgraph, center, radius, skip={ob}, cache=ob.name)
    stems = grow_stems(ob.ivy, strokes, surfaces)
    build_mesh(me, ob.ivy, stems, random.Random(ob.ivy.seed + 7), ob.matrix_world.inverted_safe(),
               depsgraph)
    ob["ivy_stems"] = len(stems)
    return len(stems)


def new_ivy(context):
    me = bpy.data.meshes.new("Ivy")
    ob = bpy.data.objects.new("Ivy", me)
    (context.collection or context.scene.collection).objects.link(ob)
    ob.ivy.is_ivy = True
    for m in _ivy_materials():
        me.materials.append(m)
    return ob


# ---------------------------------------------------------------------------
# Draw tool
# ---------------------------------------------------------------------------

def _surface_hit(context, region, rv3d, mouse, skip):
    origin = view3d_utils.region_2d_to_origin_3d(region, rv3d, mouse)
    direction = view3d_utils.region_2d_to_vector_3d(region, rv3d, mouse)
    depsgraph = context.evaluated_depsgraph_get()
    for _ in range(8):
        hit, loc, normal, _i, ob, _m = context.scene.ray_cast(depsgraph, origin, direction)
        if not hit:
            return None, None
        if ob is not None and (ob.original in skip or getattr(ob.original, "ivy", None) and
                               ob.original.ivy.is_ivy):
            origin = loc + direction * 1e-3
            continue
        if normal.dot(direction) > 0:
            normal = -normal
        return loc, normal
    return None, None


_DRAW = {"handle": None, "op": None}


def _draw_stroke(_op_unused=None, _ctx=None):
    op = _DRAW["op"]
    if op is None or len(op.points) < 2:
        return
    try:
        shader = gpu.shader.from_builtin('POLYLINE_UNIFORM_COLOR')
        batch = batch_for_shader(shader, 'LINE_STRIP', {"pos": [p for p, _n in op.points]})
        gpu.state.blend_set('ALPHA')
        gpu.state.depth_test_set('LESS_EQUAL')
        shader.uniform_float("viewportSize", gpu.state.viewport_get()[2:])
        shader.uniform_float("lineWidth", 3.0)
        shader.uniform_float("color", (0.25, 0.75, 0.2, 0.9))
        shader.bind()
        batch.draw(shader)
        gpu.state.depth_test_set('NONE')
        gpu.state.blend_set('NONE')
    except Exception:
        pass


class IVY_OT_draw(Operator):
    """Draw strokes over walls, fences or trees: ivy grows from them. Enter or right-click to """ \
        """finish"""
    bl_idname = "object.ivy_draw"
    bl_label = "Draw Ivy"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.area is not None and context.area.type == 'VIEW_3D'

    def invoke(self, context, event):
        ob = context.active_object
        if ob is None or not ob.ivy.is_ivy:
            ob = new_ivy(context)
            for o in context.selected_objects:
                o.select_set(False)
            ob.select_set(True)
            context.view_layer.objects.active = ob
        self.ivy_name = ob.name
        self.points = []
        self.drawing = False
        self.region = context.region
        self.rv3d = context.region_data
        _DRAW["op"] = self
        if _DRAW["handle"] is None:
            _DRAW["handle"] = bpy.types.SpaceView3D.draw_handler_add(_draw_stroke, (None, None),
                                                                     'WINDOW', 'POST_VIEW')
        context.window_manager.modal_handler_add(self)
        context.workspace.status_text_set("Draw Ivy: drag over surfaces to grow ivy · Enter / "
                                          "right-click: finish")
        return {'RUNNING_MODAL'}

    def _finish(self, context):
        _DRAW["op"] = None
        if _DRAW["handle"] is not None:
            bpy.types.SpaceView3D.draw_handler_remove(_DRAW["handle"], 'WINDOW')
            _DRAW["handle"] = None
        context.workspace.status_text_set(None)
        context.area.tag_redraw()

    def modal(self, context, event):
        ob = bpy.data.objects.get(self.ivy_name)
        if ob is None:
            self._finish(context)
            return {'CANCELLED'}
        context.area.tag_redraw()
        inside = (0 <= event.mouse_x - self.region.x < self.region.width and
                  0 <= event.mouse_y - self.region.y < self.region.height)
        if event.type in {'RET', 'NUMPAD_ENTER', 'ESC', 'RIGHTMOUSE'} and event.value == 'PRESS':
            self._finish(context)
            return {'FINISHED'}
        if not inside and not self.drawing:
            return {'PASS_THROUGH'}
        if event.type in {'MIDDLEMOUSE', 'WHEELUPMOUSE', 'WHEELDOWNMOUSE', 'TRACKPADPAN',
                          'TRACKPADZOOM'}:
            return {'PASS_THROUGH'}
        mouse = (event.mouse_x - self.region.x, event.mouse_y - self.region.y)
        if event.type == 'LEFTMOUSE' and event.value == 'PRESS':
            self.drawing = True
            self.points = []
        if self.drawing and event.type in {'MOUSEMOVE', 'INBETWEEN_MOUSEMOVE', 'LEFTMOUSE'}:
            loc, normal = _surface_hit(context, self.region, self.rv3d, mouse, {ob})
            if loc is not None and (not self.points or (loc - self.points[-1][0]).length > 0.02):
                self.points.append((loc.copy(), normal.copy()))
        if event.type == 'LEFTMOUSE' and event.value == 'RELEASE' and self.drawing:
            self.drawing = False
            if len(self.points) >= 2:
                add_stroke(ob, self.points)
                grow(ob, context.evaluated_depsgraph_get())
                bpy.ops.ed.undo_push(message="Draw Ivy")
            self.points = []
        return {'RUNNING_MODAL'}


class IVY_OT_regrow(Operator):
    """Grow the ivy again from its strokes"""
    bl_idname = "object.ivy_regrow"
    bl_label = "Grow Again"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.active_object is not None and context.active_object.ivy.is_ivy

    def execute(self, context):
        grow(context.active_object, context.evaluated_depsgraph_get())
        return {'FINISHED'}


class IVY_OT_clear_strokes(Operator):
    """Remove the last stroke of this ivy"""
    bl_idname = "object.ivy_remove_stroke"
    bl_label = "Remove Last Stroke"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        ob = context.active_object
        return ob is not None and ob.ivy.is_ivy and len(ob.get("ivy_strokes", [])) > 0

    def execute(self, context):
        ob = context.active_object
        strokes = [list(s) for s in ob["ivy_strokes"]][:-1]
        ob["ivy_strokes"] = strokes
        grow(ob, context.evaluated_depsgraph_get())
        return {'FINISHED'}


def draw_ivy(layout, context):
    """The Ivy section of the Scatter panel."""
    ob = context.active_object
    box = layout.box()
    row = box.row(align=True)
    row.scale_y = 1.2
    is_ivy = ob is not None and ob.ivy.is_ivy
    row.operator("object.ivy_draw", icon='GREASEPENCIL', text="Draw on Ivy" if is_ivy else "Draw Ivy")
    if not is_ivy:
        return
    s = ob.ivy
    col = box.column(align=True)
    col.use_property_split = True
    col.label(text="Growth")
    col.prop(s, "length")
    col.prop(s, "branches")
    col.prop(s, "sub_branches")
    col.prop(s, "climb", slider=True)
    col.prop(s, "cling", slider=True)
    col.prop(s, "wander", slider=True)
    col.prop(s, "gravity", slider=True)
    col.prop(s, "hang", slider=True)

    col = box.column(align=True)
    col.use_property_split = True
    col.label(text="Stems")
    col.prop(s, "stem_radius")
    col.prop(s, "stem_color")

    col = box.column(align=True)
    col.use_property_split = True
    row = col.row()
    row.label(text="Leaves")
    row.prop(s, "leaves", text="")
    sub = col.column(align=True)
    sub.active = s.leaves
    sub.prop(s, "leaf_shape")
    if s.leaf_shape == 'CUSTOM':
        sub.prop(s, "leaf_object")
    sub.prop(s, "leaf_size")
    sub.prop(s, "leaf_density")
    sub.prop(s, "leaf_random", slider=True)
    sub.prop(s, "leaf_color_a", text="Color A")
    sub.prop(s, "leaf_color_b", text="Color B")

    col = box.column(align=True)
    col.use_property_split = True
    col.label(text="Flowers & Fruit")
    col.prop(s, "fruit", text="Type")
    if s.fruit != 'NONE':
        if s.fruit == 'CUSTOM':
            col.prop(s, "fruit_object")
            col.prop(s, "fruit_hang")
        col.prop(s, "fruit_density")
        col.prop(s, "fruit_size")
        col.prop(s, "fruit_color")

    col = box.column(align=True)
    col.use_property_split = True
    col.prop(s, "seed")
    col.prop(s, "step")
    row = box.row(align=True)
    row.prop(s, "live", toggle=True, icon='FILE_REFRESH')
    row.operator("object.ivy_regrow", text="", icon='PLAY')
    row.operator("object.ivy_remove_stroke", text="", icon='LOOP_BACK')
    box.label(text="%d strokes, %d stems, %d faces" % (len(ob.get("ivy_strokes", [])),
                                                      ob.get("ivy_stems", 0), len(ob.data.polygons)))


def add_menu_func(self, context):
    self.layout.operator("object.ivy_draw", text="Ivy", icon='GREASEPENCIL')


classes = (IvySettings, IVY_OT_draw, IVY_OT_regrow, IVY_OT_clear_strokes)


def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.Object.ivy = PointerProperty(type=IvySettings)
    bpy.types.VIEW3D_MT_add.append(add_menu_func)
    import viz_scatter as vs
    vs.ivy_draw = draw_ivy


def unregister():
    import viz_scatter as vs
    vs.ivy_draw = None
    bpy.types.VIEW3D_MT_add.remove(add_menu_func)
    del bpy.types.Object.ivy
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
    if _DRAW["handle"] is not None:
        bpy.types.SpaceView3D.draw_handler_remove(_DRAW["handle"], 'WINDOW')
        _DRAW["handle"] = None
