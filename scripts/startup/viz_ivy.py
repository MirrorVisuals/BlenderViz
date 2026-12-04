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
from bpy.props import BoolProperty, FloatProperty, IntProperty, PointerProperty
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
    hang: FloatProperty(name="Hang", default=0.6, min=0.0, max=1.0, subtype='FACTOR',
                        description="How much branches hang down where nothing holds them",
                        update=_regrow)
    stem_radius: FloatProperty(name="Stem Thickness", default=0.008, min=0.0005, soft_max=0.05,
                               unit='LENGTH', update=_regrow)
    leaves: BoolProperty(name="Leaves", default=True, update=_regrow)
    leaf_size: FloatProperty(name="Leaf Size", default=0.06, min=0.005, soft_max=0.3, unit='LENGTH',
                             update=_regrow)
    leaf_density: FloatProperty(name="Leaf Density", default=30.0, min=0.0, soft_max=120.0,
                                description="Leaves per meter of stem", update=_regrow)
    leaf_random: FloatProperty(name="Size Random", default=0.4, min=0.0, max=1.0, subtype='FACTOR',
                               update=_regrow)
    step: FloatProperty(name="Detail", default=0.025, min=0.005, soft_max=0.1, unit='LENGTH',
                        description="Length of the stem segments (smaller: smoother, heavier)",
                        update=_regrow)


# ---------------------------------------------------------------------------
# Surfaces
# ---------------------------------------------------------------------------

class Surfaces:
    """The meshes the ivy grows on, near its strokes, in one BVH (world space)."""

    def __init__(self, depsgraph, center, radius, skip=()):
        verts, polys = [], []
        depsgraph = depsgraph or bpy.context.evaluated_depsgraph_get()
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
            try:
                me = ev.to_mesh()
            except RuntimeError:
                continue
            base = len(verts)
            mw = ev.matrix_world
            verts.extend(mw @ v.co for v in me.vertices)
            polys.extend([base + i for i in p.vertices] for p in me.polygons)
            ev.to_mesh_clear()
        self.bvh = BVHTree.FromPolygons(verts, polys, all_triangles=False) if polys else None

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

def _leaf_template(lobes):
    """Outline of an ivy leaf in its plane (base at the origin, along +Y), and a center point."""
    pts = []
    n = 16
    for k in range(n + 1):
        a = math.pi * k / n  # From the right of the base, round the tip, to the left.
        # Lobes at the tip and evenly to both sides (3 or 5 in all).
        lobe = abs(math.cos((a - math.pi / 2) * (lobes - 1))) ** 1.5
        r = 0.6 + 0.4 * lobe
        x = math.cos(a) * r * 0.6
        y = math.sin(a) * r * 0.9 + 0.05
        pts.append(Vector((x, y, 0.0)))
    # A notch at the base, as ivy leaves have.
    pts.append(Vector((0.0, 0.12, 0.0)))
    return pts, Vector((0.0, 0.45, 0.0))


_TEMPLATES = {k: _leaf_template(k) for k in (3, 5)}


def build_mesh(me, settings, stems, rng, to_local=None):
    s = settings
    verts, faces, mats, rand = [], [], [], []
    sides = 5
    # Stems: a tube along each, thinner to the tip.
    for stem in stems:
        count = len(stem.points)
        if count < 2:
            continue
        base = len(verts)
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
            taper = 1.0 - 0.75 * (i / (count - 1))
            r = stem.radius * taper
            for k in range(sides):
                ang = math.tau * k / sides
                verts.append(p + (side * math.cos(ang) + other * math.sin(ang)) * r)
        for i in range(count - 1):
            for k in range(sides):
                a = base + i * sides + k
                b = base + i * sides + (k + 1) % sides
                faces.append((a, b, b + sides, a + sides))
                mats.append(0)
                rand.append(0.0)
    # Leaves.
    if s.leaves and s.leaf_density > 0:
        spacing = 1.0 / s.leaf_density
        for stem in stems:
            pts = stem.points
            acc = rng.random() * spacing
            for i in range(1, len(pts)):
                seg = (pts[i] - pts[i - 1]).length
                acc += seg
                while acc >= spacing:
                    acc -= spacing
                    _add_leaf(verts, faces, mats, rand, s, stem, i, rng)
    me.clear_geometry()
    if to_local is not None:
        verts = [to_local @ v for v in verts]
    me.from_pydata([tuple(v) for v in verts], [], faces)
    if faces:
        me.polygons.foreach_set("material_index", mats)
        me.polygons.foreach_set("use_smooth", [True] * len(faces))
    attr = me.attributes.get("ivy_random") or me.attributes.new("ivy_random", 'FLOAT', 'FACE')
    if faces:
        attr.data.foreach_set("value", rand)
    me.update()


def _add_leaf(verts, faces, mats, rand, s, stem, i, rng):
    p = stem.points[i]
    n = stem.normals[i]
    t = stem.points[i] - stem.points[i - 1]
    t = t.normalized() if t.length > 1e-9 else UP
    side = t.cross(n)
    side = side.normalized() if side.length > 1e-6 else t.orthogonal().normalized()
    # The leaf stalk points sideways and a bit down, the leaf faces away from the surface.
    sgn = 1.0 if rng.random() < 0.5 else -1.0
    stalk = (side * sgn * 0.8 - UP * 0.35 + n * 0.3 + t * rng.uniform(-0.3, 0.3))
    stalk = stalk.normalized() if stalk.length > 1e-9 else side
    size = s.leaf_size * (1.0 - s.leaf_random * rng.random())
    if stem.depth >= 2:
        size *= 0.8
    normal = (n * 1.0 + UP * 0.35 + _random_unit(rng) * 0.25).normalized()
    y_axis = stalk - normal * stalk.dot(normal)
    y_axis = y_axis.normalized() if y_axis.length > 1e-6 else normal.orthogonal().normalized()
    x_axis = y_axis.cross(normal).normalized()
    origin = p + stalk * size * 0.35 + normal * s.stem_radius
    outline, center = _TEMPLATES[3 if rng.random() < 0.5 else 5]
    cup = 0.12 + 0.1 * rng.random()
    base = len(verts)

    def place(v):
        z = -cup * (v.x * v.x * 4.0) + 0.08 * v.y
        return origin + (x_axis * v.x + y_axis * v.y + normal * z) * size

    verts.append(place(center))
    for v in outline:
        verts.append(place(v))
    r = rng.random()
    m = len(outline)
    for k in range(m):
        faces.append((base, base + 1 + k, base + 1 + (k + 1) % m))
        mats.append(1)
        rand.append(r)


def _materials(me):
    if len(me.materials) >= 2:
        return
    stem = bpy.data.materials.get("Ivy Stem") or bpy.data.materials.new("Ivy Stem")
    if not stem.get("ivy_made"):
        stem["ivy_made"] = True
        bsdf = stem.node_tree.nodes.get("Principled BSDF")
        if bsdf:
            bsdf.inputs["Base Color"].default_value = (0.09, 0.055, 0.03, 1.0)
            bsdf.inputs["Roughness"].default_value = 0.85
    leaf = bpy.data.materials.get("Ivy Leaf") or bpy.data.materials.new("Ivy Leaf")
    if not leaf.get("ivy_made"):
        leaf["ivy_made"] = True
        nt = leaf.node_tree
        bsdf = nt.nodes.get("Principled BSDF")
        attr = nt.nodes.new("ShaderNodeAttribute")
        attr.attribute_type = 'GEOMETRY'
        attr.attribute_name = "ivy_random"
        ramp = nt.nodes.new("ShaderNodeValToRGB")
        ramp.color_ramp.elements[0].color = (0.012, 0.045, 0.008, 1.0)
        ramp.color_ramp.elements[1].color = (0.05, 0.11, 0.018, 1.0)
        nt.links.new(attr.outputs["Fac"], ramp.inputs["Fac"])
        if bsdf:
            nt.links.new(ramp.outputs["Color"], bsdf.inputs["Base Color"])
            bsdf.inputs["Roughness"].default_value = 0.45
            if "Coat Weight" in bsdf.inputs:
                bsdf.inputs["Coat Weight"].default_value = 0.15
        leaf.use_backface_culling = False
    me.materials.clear()
    me.materials.append(stem)
    me.materials.append(leaf)


def grow(ob, depsgraph=None):
    """Grow the ivy object again from its strokes and settings."""
    strokes = strokes_of(ob)
    me = ob.data
    _materials(me)
    if not strokes:
        me.clear_geometry()
        return 0
    pts = [p for st in strokes for p, _n in st]
    center = sum(pts, Vector()) / len(pts)
    radius = max((p - center).length for p in pts) + ob.ivy.length * 1.5 + 1.0
    surfaces = Surfaces(depsgraph, center, radius, skip={ob})
    stems = grow_stems(ob.ivy, strokes, surfaces)
    build_mesh(me, ob.ivy, stems, random.Random(ob.ivy.seed + 7), ob.matrix_world.inverted_safe())
    ob["ivy_stems"] = len(stems)
    return len(stems)


def new_ivy(context):
    me = bpy.data.meshes.new("Ivy")
    ob = bpy.data.objects.new("Ivy", me)
    (context.collection or context.scene.collection).objects.link(ob)
    ob.ivy.is_ivy = True
    _materials(me)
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
    row.operator("object.ivy_draw", icon='GREASEPENCIL',
                 text="Draw on Ivy" if ob is not None and ob.ivy.is_ivy else "Draw Ivy")
    if ob is None or not ob.ivy.is_ivy:
        return
    s = ob.ivy
    col = box.column(align=True)
    col.use_property_split = True
    col.prop(s, "length")
    col.prop(s, "branches")
    col.prop(s, "sub_branches")
    col.prop(s, "climb", slider=True)
    col.prop(s, "cling", slider=True)
    col.prop(s, "wander", slider=True)
    col.prop(s, "hang", slider=True)
    col.prop(s, "stem_radius")
    col.separator()
    col.prop(s, "leaves")
    sub = col.column(align=True)
    sub.active = s.leaves
    sub.prop(s, "leaf_size")
    sub.prop(s, "leaf_density")
    sub.prop(s, "leaf_random", slider=True)
    col.separator()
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
