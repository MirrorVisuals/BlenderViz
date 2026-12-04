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
            key = (ob.name, ev.data.as_pointer(), len(ev.data.vertices), _matrix_key(ev.matrix_world))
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


class MeshBuilder:
    def __init__(self):
        self.verts, self.faces, self.mats, self.rand, self.colors = [], [], [], [], []

    def add(self, verts, faces, mat, color, rand=0.0):
        base = len(self.verts)
        self.verts.extend(verts)
        for f in faces:
            self.faces.append(tuple(base + i for i in f))
            self.mats.append(mat)
            self.rand.append(rand)
            self.colors.append(color)

    def add_custom(self, data, matrix, slot_base, color, rand):
        verts, faces, mats = data[:3]
        base = len(self.verts)
        self.verts.extend(matrix @ v for v in verts)
        for f, m in zip(faces, mats):
            self.faces.append(tuple(base + i for i in f))
            self.mats.append(slot_base + m)
            self.rand.append(rand)
            self.colors.append(color)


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
    materials = [m for m in ob.data.materials]
    if not verts or not faces:
        return None
    size = max(max(v[i] for v in verts) - min(v[i] for v in verts) for i in range(3)) or 1.0
    verts = [v / size for v in verts]
    return verts, faces, mats, materials


def _mix(a, b, t):
    return (a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t, a[2] + (b[2] - a[2]) * t, 1.0)


def _vary(c, rng, amount=0.15):
    f = 1.0 + rng.uniform(-amount, amount)
    return (min(c[0] * f, 1.0), min(c[1] * f, 1.0), min(c[2] * f, 1.0), 1.0)


# Material slots: the ivy's own, then those of a custom leaf and a custom flower or fruit.
SLOT_STEM, SLOT_LEAF, SLOT_PETAL, SLOT_FRUIT, SLOT_CENTER = range(5)


def build_mesh(me, settings, stems, rng, to_local=None, depsgraph=None):
    s = settings
    mb = MeshBuilder()
    sides = 5
    stem_color = tuple(s.stem_color) + (1.0,)
    # Stems: a tube along each, thinner to the tip.
    for stem in stems:
        count = len(stem.points)
        if count < 2:
            continue
        verts, faces = [], []
        prev_side = None
        for i, p in enumerate(stem.points):
            a = stem.points[max(i - 1, 0)]
            b = stem.points[min(i + 1, count - 1)]
            t = (b - a)
            t = t.normalized() if t.length > 1e-9 else UP
            side = t.cross(stem.normals[i])
            if side.length < 1e-6:
                side = prev_side if prev_side is not None else t.orthogonal()
            side = side.normalized()
            prev_side = side
            other = t.cross(side).normalized()
            r = stem.radius * (1.0 - 0.75 * (i / (count - 1)))
            for k in range(sides):
                ang = math.tau * k / sides
                verts.append(p + (side * math.cos(ang) + other * math.sin(ang)) * r)
        for i in range(count - 1):
            for k in range(sides):
                a = i * sides + k
                b = i * sides + (k + 1) % sides
                faces.append((a, b, b + sides, a + sides))
        mb.add(verts, faces, SLOT_STEM, stem_color)

    materials = _ivy_materials()
    custom_leaf = _object_geometry(s.leaf_object, depsgraph) if s.leaf_shape == 'CUSTOM' else None
    custom_fruit = _object_geometry(s.fruit_object, depsgraph) if s.fruit == 'CUSTOM' else None
    leaf_base = len(materials)
    if custom_leaf:
        materials += custom_leaf[3] or [materials[SLOT_LEAF]]
    fruit_base = len(materials)
    if custom_fruit:
        materials += custom_fruit[3] or [materials[SLOT_FRUIT]]

    def along(density, place, skip_vine=False):
        if density <= 0:
            return
        spacing = 1.0 / density
        for stem in stems:
            if skip_vine and stem.depth == 0:
                continue
            pts = stem.points
            acc = rng.random() * spacing
            for i in range(1, len(pts)):
                acc += (pts[i] - pts[i - 1]).length
                while acc >= spacing:
                    acc -= spacing
                    place(stem, i)

    if s.leaves:
        along(s.leaf_density, lambda stem, i: _add_leaf(mb, s, stem, i, rng, custom_leaf, leaf_base))
    if s.fruit != 'NONE' and (s.fruit != 'CUSTOM' or custom_fruit):
        along(s.fruit_density, lambda stem, i: _add_fruit(mb, s, stem, i, rng, custom_fruit, fruit_base),
              skip_vine=s.fruit in {'GRAPES', 'BERRIES'})

    me.clear_geometry()
    me.materials.clear()
    for m in materials:
        me.materials.append(m)
    verts = mb.verts if to_local is None else [to_local @ v for v in mb.verts]
    me.from_pydata([tuple(v) for v in verts], [], mb.faces)
    n = len(mb.faces)
    if n:
        me.polygons.foreach_set("material_index", mb.mats)
        me.polygons.foreach_set("use_smooth", [True] * n)
    attr = me.attributes.get("ivy_random") or me.attributes.new("ivy_random", 'FLOAT', 'FACE')
    col = me.attributes.get("ivy_color") or me.attributes.new("ivy_color", 'FLOAT_COLOR', 'FACE')
    if n:
        attr.data.foreach_set("value", mb.rand)
        col.data.foreach_set("color", [c for rgba in mb.colors for c in rgba])
    me.update()


def _frame(normal, forward):
    """Leaf axes: y along forward (in the leaf plane), z the normal."""
    y = forward - normal * forward.dot(normal)
    y = y.normalized() if y.length > 1e-6 else normal.orthogonal().normalized()
    x = y.cross(normal).normalized()
    return x, y, normal


def _add_leaf(mb, s, stem, i, rng, custom, slot_base):
    p = stem.points[i]
    n = stem.normals[i]
    t = stem.points[i] - stem.points[i - 1]
    t = t.normalized() if t.length > 1e-9 else UP
    side = t.cross(n)
    side = side.normalized() if side.length > 1e-6 else t.orthogonal().normalized()
    # The leaf stalk points sideways and a bit down, the leaf faces away from the surface.
    sgn = 1.0 if rng.random() < 0.5 else -1.0
    stalk = side * sgn * 0.8 - UP * 0.35 + n * 0.3 + t * rng.uniform(-0.3, 0.3)
    stalk = stalk.normalized() if stalk.length > 1e-9 else side
    size = s.leaf_size * (1.0 - s.leaf_random * rng.random())
    if stem.depth >= 2:
        size *= 0.8
    normal = (n * 1.0 + UP * 0.35 + _random_unit(rng) * 0.25).normalized()
    x_axis, y_axis, z_axis = _frame(normal, stalk)
    origin = p + stalk * size * 0.35 + normal * s.stem_radius
    r = rng.random()
    color = _mix(s.leaf_color_a, s.leaf_color_b, r)
    if custom is not None:
        m = Matrix((x_axis * size, y_axis * size, z_axis * size)).transposed().to_4x4()
        m.translation = origin
        mb.add_custom(custom, m, slot_base, color, r)
        return
    outlines = LEAF_OUTLINES.get(s.leaf_shape) or LEAF_OUTLINES['IVY']
    outline, center = outlines[rng.randrange(len(outlines))]
    cup = 0.12 + 0.1 * rng.random()

    def place(v):
        z = -cup * (v.x * v.x * 4.0) + 0.08 * v.y
        return origin + (x_axis * v.x + y_axis * v.y + z_axis * z) * size

    verts = [place(center)] + [place(v) for v in outline]
    m = len(outline)
    faces = [(0, 1 + k, 1 + (k + 1) % m) for k in range(m)]
    mb.add(verts, faces, SLOT_LEAF, color, r)


def _add_fruit(mb, s, stem, i, rng, custom, slot_base):
    p = stem.points[i]
    n = stem.normals[i]
    hanging = s.fruit == 'GRAPES' or (s.fruit == 'CUSTOM' and s.fruit_hang)
    if hanging and n.dot(UP) > 0.7:
        return  # The stem lies on the ground or a top: no room to hang.
    size = s.fruit_size * rng.uniform(0.75, 1.15)
    color = _vary(tuple(s.fruit_color), rng)
    r = rng.random()
    down = Vector((0, 0, -1))
    if s.fruit == 'CUSTOM':
        if s.fruit_hang:
            x_axis, y_axis, z_axis = _frame(-down, n)  # -Z of the object hangs down.
        else:
            x_axis, y_axis, z_axis = _frame(n, UP)  # +Z of the object faces out.
        m = Matrix((x_axis * size, y_axis * size, z_axis * size)).transposed().to_4x4()
        m.translation = p + n * s.stem_radius * 2.0
        mb.add_custom(custom, m, slot_base, color, r)
    elif s.fruit == 'FLOWERS':
        facing = (n + UP * 0.3 + _random_unit(rng) * 0.2).normalized()
        x_axis, y_axis, z_axis = _frame(facing, UP)
        center = p + facing * (s.stem_radius * 2.0 + size * 0.1)
        petals = 5
        twist = rng.random() * math.tau
        for k in range(petals):
            a = twist + math.tau * k / petals
            d = x_axis * math.cos(a) + y_axis * math.sin(a)
            w = x_axis * -math.sin(a) + y_axis * math.cos(a)
            outline = [center + d * size * 0.08 + z_axis * size * 0.02]
            for j in range(1, 8):
                t = j / 8.0
                half = math.sin(math.pi * t) ** 0.8 * size * 0.16
                along = size * (0.08 + 0.42 * t)
                lift = z_axis * size * 0.12 * t * t
                outline.append(center + d * along + w * half + lift)
            outline.append(center + d * size * 0.52 + z_axis * size * 0.12)
            for j in range(7, 0, -1):
                t = j / 8.0
                half = math.sin(math.pi * t) ** 0.8 * size * 0.16
                along = size * (0.08 + 0.42 * t)
                lift = z_axis * size * 0.12 * t * t
                outline.append(center + d * along - w * half + lift)
            verts = [center + d * size * 0.25 + z_axis * size * 0.04] + outline
            faces = [(0, 1 + j, 1 + (j + 1) % len(outline)) for j in range(len(outline))]
            mb.add(verts, faces, SLOT_PETAL, color, r)
        sv, sf = _SPHERE_SMALL
        mb.add([center + v * size * 0.09 for v in sv], sf, SLOT_CENTER, (0.8, 0.55, 0.05, 1.0), r)
    elif s.fruit == 'GRAPES':
        top = p + n * (s.stem_radius * 2.0 + size * 0.25)
        # The stalk, then the bunch: rings of grapes, narrower to the bottom.
        stalk = [top + down * size * 0.15 * j for j in range(3)]
        mb.add([q + v for q in stalk for v in (Vector((0.002, 0, 0)), Vector((-0.001, 0.0017, 0)),
                                                Vector((-0.001, -0.0017, 0)))],
               [(0, 1, 4, 3), (1, 2, 5, 4), (2, 0, 3, 5), (3, 4, 7, 6), (4, 5, 8, 7), (5, 3, 6, 8)],
               SLOT_STEM, tuple(s.stem_color) + (1.0,), r)
        grape = size * 0.085
        rows = 7
        sv, sf = _SPHERE
        start = top + down * size * 0.25
        for row in range(rows):
            f = row / (rows - 1)
            ring = size * 0.28 * (1.0 - f) ** 0.7 + grape * 0.3
            count = max(1, int(round(math.tau * ring / (grape * 2.1))))
            off = rng.random() * math.tau
            for k in range(count):
                a = off + math.tau * k / count
                c = start + down * (f * size * 0.75) + Vector((math.cos(a), math.sin(a), 0)) * ring
                c += _random_unit(rng) * grape * 0.25
                g = grape * rng.uniform(0.85, 1.1)
                mb.add([c + v * g for v in sv], sf, SLOT_FRUIT, _vary(color, rng, 0.1), r)
    elif s.fruit == 'BERRIES':
        base = p + n * (s.stem_radius * 2.0 + size * 0.1)
        berry = size * 0.12
        sv, sf = _SPHERE_SMALL
        for k in range(rng.randrange(5, 10)):
            d = (_random_unit(rng) + n * 0.8 + down * 0.3).normalized()
            c = base + d * size * rng.uniform(0.2, 0.35)
            mb.add([c + v * berry for v in sv], sf, SLOT_FRUIT, _vary(color, rng, 0.1), r)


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
