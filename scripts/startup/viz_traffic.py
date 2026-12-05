"""BlenderViz traffic: roads, junctions, cars and traffic lights.

Draw curves and press New Road: each becomes a street with lanes both ways, kerbs and pavements,
and fills with cars. Where two roads cross or meet, Add Junction makes a junction: the roads are
cut back, the corners get kerbs, and cars turn left, right or go straight on, signalling before
they turn. With lights each arm gets green in turn, then the pedestrians on all crossings;
without lights cars take turns. Add a crossing and a street gets a zebra and lights mid-block.
Cars follow each other, stop at red (brake lights on), and on streets with more than one lane
each way overtake and move back, signalling first. Cars are simple boxes for now.
"""
import bisect
import math
import random

import bpy
import bmesh
from bpy.props import BoolProperty, CollectionProperty, EnumProperty, FloatProperty, IntProperty, PointerProperty
from mathutils import Vector

ROOT = "Traffic"
STEP = 0.5                      # road sampling, metres
AMBER, ALL_RED, PED_CLEAR = 3.0, 2.0, 5.0
ZEBRA = 3.0                     # zebra width along the road
STOP_BACK = 1.5                 # stop line distance before the zebra
LC_SIGNAL, LC_MOVE = 1.6, 3.0   # lane change: signal first, then move over
BLINK = 1.5                     # indicator flashes a second

# name, length, width, height, cabin from / to (of the length, from the back), cabin height, weight
CAR_TYPES = (
    ("compact", 3.9, 1.75, 1.48, 0.12, 0.70, 0.58, 3),
    ("sedan", 4.7, 1.84, 1.45, 0.20, 0.72, 0.56, 4),
    ("suv", 4.8, 1.95, 1.75, 0.10, 0.74, 0.70, 3),
    ("van", 5.3, 2.00, 2.15, 0.02, 0.84, 1.20, 1),
)
COLOURS = ((0.85, 0.85, 0.85), (0.03, 0.03, 0.035), (0.45, 0.46, 0.48), (0.22, 0.23, 0.25), (0.05, 0.09, 0.22),
           (0.45, 0.04, 0.03), (0.75, 0.75, 0.72), (0.10, 0.18, 0.12), (0.30, 0.22, 0.14), (0.55, 0.57, 0.60))
# IDM
ACC, DEC, GAP0, HEADWAY = 1.5, 2.2, 2.0, 1.3


# ---------------------------------------------------------------- materials

def _attr(nt, name):
    a = nt.nodes.new("ShaderNodeAttribute")
    a.attribute_type = 'OBJECT'
    a.attribute_name = name
    return a


def _material(name, base, rough=0.5, glow=None, glow_col=None, metal=0.0, obj_colour=False):
    """A material; glow: [(object property, strength), ...] summed into the emission."""
    m = bpy.data.materials.get(name)
    if m is not None:
        return m
    m = bpy.data.materials.new(name)
    try:
        m.use_nodes = True
    except Exception:
        pass
    nt = m.node_tree
    b = nt.nodes.get("Principled BSDF")
    b.inputs["Base Color"].default_value = (*base, 1)
    b.inputs["Roughness"].default_value = rough
    b.inputs["Metallic"].default_value = metal
    m.diffuse_color = (*base, 1)
    if obj_colour:
        info = nt.nodes.new("ShaderNodeObjectInfo")
        nt.links.new(info.outputs["Color"], b.inputs["Base Color"])
    if glow:
        b.inputs["Emission Color"].default_value = (*(glow_col or base), 1)
        total = None
        for prop, k in glow:
            a = _attr(nt, prop)
            mul = nt.nodes.new("ShaderNodeMath"); mul.operation = 'MULTIPLY'
            mul.inputs[1].default_value = k
            nt.links.new(a.outputs["Fac"], mul.inputs[0])
            if total is None:
                total = mul
            else:
                add = nt.nodes.new("ShaderNodeMath"); add.operation = 'ADD'
                nt.links.new(total.outputs[0], add.inputs[0]); nt.links.new(mul.outputs[0], add.inputs[1])
                total = add
        nt.links.new(total.outputs[0], b.inputs["Emission Strength"])
    return m


def car_materials():
    return [
        _material("Traffic Car Body", (0.5, 0.5, 0.5), 0.3, metal=0.4, obj_colour=True),
        _material("Traffic Car Glass", (0.02, 0.025, 0.03), 0.08),
        _material("Traffic Headlight", (0.8, 0.8, 0.75), 0.2, [("lights", 4.0)], (1.0, 0.93, 0.8)),
        _material("Traffic Rear Light", (0.25, 0.01, 0.01), 0.3, [("lights", 0.5), ("brake", 2.5)], (1.0, 0.0, 0.0)),
        _material("Traffic Indicator Left", (0.35, 0.18, 0.02), 0.3, [("ind_l", 4.0)], (1.0, 0.45, 0.02)),
        _material("Traffic Indicator Right", (0.35, 0.18, 0.02), 0.3, [("ind_r", 4.0)], (1.0, 0.45, 0.02)),
        _material("Traffic Tyre", (0.02, 0.02, 0.02), 0.8),
    ]


def signal_materials():
    return [
        _material("Traffic Signal Pole", (0.25, 0.26, 0.27), 0.5, metal=0.6),
        _material("Traffic Signal Housing", (0.03, 0.03, 0.03), 0.6),
        _material("Traffic Signal Red", (0.08, 0.0, 0.0), 0.2, [("r", 3.0)], (1.0, 0.03, 0.01)),
        _material("Traffic Signal Amber", (0.08, 0.04, 0.0), 0.2, [("a", 3.0)], (1.0, 0.45, 0.0)),
        _material("Traffic Signal Green", (0.0, 0.06, 0.03), 0.2, [("g", 3.0)], (0.05, 1.0, 0.45)),
        _material("Traffic Walk Red", (0.08, 0.0, 0.0), 0.2, [("pr", 3.0)], (1.0, 0.03, 0.01)),
        _material("Traffic Walk Green", (0.0, 0.06, 0.03), 0.2, [("pg", 3.0)], (0.05, 1.0, 0.45)),
    ]


def road_materials():
    return [
        _material("Traffic Asphalt", (0.045, 0.045, 0.05), 0.85),
        _material("Traffic Pavement", (0.32, 0.31, 0.30), 0.8),
        _material("Traffic Kerb", (0.45, 0.45, 0.44), 0.7),
        _material("Traffic Marking", (0.8, 0.8, 0.78), 0.6),
    ]


# ---------------------------------------------------------------- mesh helpers

def _box(bm, c, ax, size, mat):
    """A box at c with axes ax = (forward, left, up) and size (along each)."""
    f, l, u = ax
    hx, hy, hz = size[0] / 2, size[1] / 2, size[2] / 2
    vs = [bm.verts.new(c + f * (sx * hx) + l * (sy * hy) + u * (sz * hz))
          for sx in (-1, 1) for sy in (-1, 1) for sz in (-1, 1)]
    for q in ((0, 1, 3, 2), (4, 6, 7, 5), (0, 4, 5, 1), (2, 3, 7, 6), (0, 2, 6, 4), (1, 5, 7, 3)):
        face = bm.faces.new([vs[i] for i in q])
        face.material_index = mat
    return vs


def _quad(bm, c, right, up, w, h, mat):
    """A flat panel facing right x up."""
    vs = [bm.verts.new(c + right * (sx * w / 2) + up * (sy * h / 2)) for sx, sy in ((-1, -1), (1, -1), (1, 1), (-1, 1))]
    face = bm.faces.new(vs)
    face.material_index = mat
    return face


def car_mesh(kind):
    """The mesh of a car type: forward +X, left +Y, standing on z = 0, centred."""
    name = "Traffic Car " + kind
    me = bpy.data.meshes.get(name)
    if me is not None:
        return me
    _, L, W, H, c0, c1, ch, _ = next(t for t in CAR_TYPES if t[0] == kind)
    bm = bmesh.new()
    X, Y, Z = Vector((1, 0, 0)), Vector((0, 1, 0)), Vector((0, 0, 1))
    clear = 0.28
    hb = H - ch
    _box(bm, Vector((0, 0, (clear + hb) / 2)), (X, Y, Z), (L, W, hb - clear), 0)
    cx0, cx1 = -L / 2 + c0 * L, -L / 2 + c1 * L
    _box(bm, Vector(((cx0 + cx1) / 2, 0, hb + ch / 2)), (X, Y, Z), (cx1 - cx0, W * 0.9, ch), 1)
    r = 0.33
    for sx in (-1, 1):
        for sy in (-1, 1):
            _box(bm, Vector((sx * (L / 2 - 0.85), sy * (W / 2 - 0.13), r)), (X, Y, Z), (2 * r, 0.24, 2 * r), 6)
    zl = hb - 0.16
    e = 0.006
    for sy in (-1, 1):
        _quad(bm, Vector((L / 2 + e, sy * (W / 2 - 0.36), zl)), -Y, Z, 0.38, 0.13, 2)            # headlights
        _quad(bm, Vector((-L / 2 - e, sy * (W / 2 - 0.28), zl)), Y, Z, 0.30, 0.16, 3)           # rear lights
        ind = 4 if sy > 0 else 5
        _quad(bm, Vector((L / 2 + e, sy * (W / 2 - 0.08), zl)), -Y, Z, 0.11, 0.11, ind)           # indicators
        _quad(bm, Vector((-L / 2 - e, sy * (W / 2 - 0.07), zl)), Y, Z, 0.10, 0.12, ind)
        _quad(bm, Vector((L / 2 - 0.75, sy * (W / 2 + e), zl - 0.05)), X * sy, Z, 0.10, 0.05, ind)  # side repeater
    bm.normal_update()
    bmesh.ops.recalc_face_normals(bm, faces=bm.faces)
    me = bpy.data.meshes.new(name)
    bm.to_mesh(me)
    bm.free()
    for m in car_materials():
        me.materials.append(m)
    return me


# ---------------------------------------------------------------- the road line

class Line:
    """A road's centre line, sampled every STEP metres: position, direction and left at any s."""

    def __init__(self, curve):
        dg = bpy.context.evaluated_depsgraph_get()
        ev = curve.evaluated_get(dg)
        me = ev.to_mesh()
        mw = curve.matrix_world
        pts = [mw @ v.co for v in me.vertices]
        ev.to_mesh_clear()
        sp = curve.data.splines[0] if curve.data.splines else None
        self.cyclic = bool(sp and sp.use_cyclic_u)
        if len(pts) < 2:
            raise ValueError("%s is too short for a road" % curve.name)
        if self.cyclic:
            pts.append(pts[0].copy())
        acc = [0.0]
        for a, b in zip(pts, pts[1:]):
            acc.append(acc[-1] + (b - a).length)
        self.length = acc[-1]
        n = max(2, int(math.ceil(self.length / STEP)) + 1)
        self.S = [self.length * i / (n - 1) for i in range(n)]
        self.P = []
        k = 0
        for s in self.S:
            while k < len(acc) - 2 and acc[k + 1] < s:
                k += 1
            seg = acc[k + 1] - acc[k]
            f = (s - acc[k]) / seg if seg > 1e-9 else 0.0
            self.P.append(pts[k].lerp(pts[k + 1], f))
        self.T, self.N = [], []
        m = len(self.P)
        for i in range(m):
            if self.cyclic:
                a, b = self.P[(i - 1) % (m - 1)], self.P[(i + 1) % (m - 1)]
            else:
                a, b = self.P[max(0, i - 1)], self.P[min(m - 1, i + 1)]
            t = Vector((b.x - a.x, b.y - a.y, 0.0))
            t = t.normalized() if t.length > 1e-9 else Vector((1, 0, 0))
            self.T.append(t)
            self.N.append(Vector((-t.y, t.x, 0.0)))

    def at(self, s):
        """(point, direction, left) at s along the centre line."""
        if self.cyclic:
            s %= self.length
        elif s < 0.0 or s > self.length:            # past an end: straight on
            e = 0 if s < 0.0 else -1
            t = self.T[e]
            return self.P[e] + t * (s if s < 0.0 else s - self.length), t.copy(), self.N[e].copy()
        i = min(len(self.S) - 2, max(0, bisect.bisect_right(self.S, s) - 1))
        f = (s - self.S[i]) / (self.S[i + 1] - self.S[i])
        t = self.T[i].lerp(self.T[i + 1], f)
        t = t.normalized() if t.length > 1e-9 else self.T[i]
        return self.P[i].lerp(self.P[i + 1], f), t, Vector((-t.y, t.x, 0.0))

    def nearest(self, p):
        """(s, distance) of the centre line point nearest to p (in plan)."""
        best, bd = 0.0, 1e18
        for i in range(len(self.P) - 1):
            a, b = self.P[i].xy, self.P[i + 1].xy
            ab = b - a
            L2 = ab.length_squared
            f = 0.0 if L2 < 1e-12 else min(1.0, max(0.0, (p.xy - a).dot(ab) / L2))
            d = (a + ab * f - p.xy).length
            if d < bd:
                best, bd = self.S[i] + (self.S[i + 1] - self.S[i]) * f, d
        return best, bd


# ---------------------------------------------------------------- settings

def _upd(self, context):
    if not _BUSY:
        try:
            rebuild_all(context.scene)
        except Exception as e:
            print("traffic:", e)


class TrafficCrossing(bpy.types.PropertyGroup):
    s: FloatProperty(name="Position", default=50.0, min=0.0, unit='LENGTH', update=_upd,
                     description="Where the crossing is, along the road")
    signals: BoolProperty(name="Traffic Lights", default=True, update=_upd)
    green: FloatProperty(name="Green", default=20.0, min=4.0, soft_max=90.0, unit='TIME_ABSOLUTE', update=_upd,
                         description="Seconds of green for the cars")
    walk: FloatProperty(name="Walk", default=10.0, min=4.0, soft_max=40.0, unit='TIME_ABSOLUTE', update=_upd,
                        description="Seconds of green for the pedestrians")
    offset: FloatProperty(name="Offset", default=0.0, unit='TIME_ABSOLUTE', update=_upd,
                          description="Shift of this crossing's light cycle")


class TrafficRoad(bpy.types.PropertyGroup):
    enabled: BoolProperty(default=False)
    lanes: IntProperty(name="Lanes", default=1, min=1, max=4, update=_upd, description="Lanes each way")
    one_way: BoolProperty(name="One Way", default=False, update=_upd)
    drive: EnumProperty(name="Drive", items=(("RIGHT", "Right", "Traffic keeps to the right"),
                                             ("LEFT", "Left", "Traffic keeps to the left")), update=_upd)
    lane_width: FloatProperty(name="Lane Width", default=3.25, min=2.5, max=5.0, unit='LENGTH', update=_upd)
    pavement: FloatProperty(name="Pavement", default=2.5, min=0.0, max=10.0, unit='LENGTH', update=_upd)
    kerb: FloatProperty(name="Kerb", default=0.12, min=0.0, max=0.4, unit='LENGTH', update=_upd)
    speed: FloatProperty(name="Speed Limit", default=50.0, min=5.0, max=130.0, update=_upd, description="km/h")
    flow: FloatProperty(name="Cars a Minute", default=8.0, min=0.0, max=40.0, update=_upd,
                        description="Cars entering each lane a minute at an open end (and how full the road starts)")
    lights: BoolProperty(name="Headlights", default=True, update=_upd)
    seed: IntProperty(name="Seed", default=0, update=_upd)
    crossings: CollectionProperty(type=TrafficCrossing)


class TrafficJunction(bpy.types.PropertyGroup):
    enabled: BoolProperty(default=False)
    signals: BoolProperty(name="Traffic Lights", default=True, update=_upd,
                          description="Lights give each arm its turn, then the pedestrians; without them "
                                      "cars take turns")
    green: FloatProperty(name="Green", default=20.0, min=4.0, soft_max=60.0, unit='TIME_ABSOLUTE', update=_upd,
                         description="Seconds of green for each arm")
    walk: FloatProperty(name="Walk", default=9.0, min=0.0, soft_max=40.0, unit='TIME_ABSOLUTE', update=_upd,
                        description="Seconds of green for the pedestrians on every crossing (0: none)")
    offset: FloatProperty(name="Offset", default=0.0, unit='TIME_ABSOLUTE', update=_upd)
    left: FloatProperty(name="Left", default=0.25, min=0.0, max=1.0, subtype='FACTOR', update=_upd,
                        description="Share of cars turning left")
    right: FloatProperty(name="Right", default=0.25, min=0.0, max=1.0, subtype='FACTOR', update=_upd,
                         description="Share of cars turning right")
    arrow: FloatProperty(name="Turn Across", default=5.0, min=0.0, soft_max=20.0, unit='TIME_ABSOLUTE', update=_upd,
                         description="Seconds of green after each green for the cars turning across the oncoming "
                                     "lanes (0: they only find gaps)")
    corner: FloatProperty(name="Corner Radius", default=5.0, min=1.0, max=20.0, unit='LENGTH', update=_upd)


_BUSY = False
LAST = {}                       # "cars" -> the cars of the last build, "tracks" -> the tracks (for checks)


# ---------------------------------------------------------------- layout of a road

def lanes_of(r):
    """[(direction, k, offset)] with offset to the left of the centre line; k = 0 innermost."""
    out = []
    side = 1.0 if r.drive == 'LEFT' else -1.0          # forward lanes are on this side of the centre
    if r.one_way:
        for k in range(r.lanes):
            out.append((1, k, side * (k - (r.lanes - 1) / 2.0) * r.lane_width))
        return out
    for d in (1, -1):
        for k in range(r.lanes):
            out.append((d, k, d * side * (k + 0.5) * r.lane_width))
    return out


def half_width(r):
    return r.lanes * r.lane_width / (2.0 if r.one_way else 1.0)


def signal_state(cr, t):
    """A mid-block crossing at time t: (cars 'G' 'A' 'R', walkers 'G' 'R')."""
    if not cr.signals:
        return "G", "R"
    cyc = cr.green + AMBER + ALL_RED + cr.walk + PED_CLEAR
    x = (t + cr.offset) % cyc
    car = "G" if x < cr.green else ("A" if x < cr.green + AMBER else "R")
    w0 = cr.green + AMBER + ALL_RED
    return car, ("G" if w0 <= x < w0 + cr.walk else "R")


def arm_state(jp, n_groups, g, t, far=False):
    """A junction arm (in signal group g) at time t: opposite arms share a green, then cars turning
    across get a short green of their own; the groups take turns, then all walkers cross.
    Returns (cars, walkers); far: for the cars turning across."""
    arrow = jp.arrow + AMBER + ALL_RED if jp.arrow > 0 else 0.0
    slot = jp.green + AMBER + ALL_RED + arrow
    walk = jp.walk + PED_CLEAR if jp.walk > 0 else 0.0
    cyc = n_groups * slot + walk
    x = (t + jp.offset) % cyc
    x0 = g * slot

    def phase(a, length):
        return "G" if a <= x < a + length else ("A" if a + length <= x < a + length + AMBER else "R")
    car = phase(x0, jp.green)
    if far and jp.arrow > 0 and car == "R":
        car = phase(x0 + jp.green + AMBER + ALL_RED, jp.arrow)
    w = "G" if jp.walk > 0 and n_groups * slot <= x < n_groups * slot + jp.walk else "R"
    return car, w


# ---------------------------------------------------------------- the network: roads, junctions, arms

class Junction:
    """A junction: where roads meet. Arms point away from it, one per road end at it."""

    def __init__(self, ob):
        self.ob = ob
        self.jp = ob.traffic_junction
        self.at = ob.matrix_world.translation.copy()
        self.arms = []           # dicts: road, s (where the arm is cut), side (+1: road s grows away), u
        self.R = 0.0
        self.holder, self.since, self.banned, self.ban_until = None, 0.0, None, -1e9


def _roads(scene):
    return [o for o in scene.objects if o.type == 'CURVE' and o.traffic_road.enabled]


def _junction_objects(scene):
    return [o for o in scene.objects if o.type == 'EMPTY' and o.traffic_junction.enabled]


def layout(scene):
    """Roads (curve, Line), junctions with their arms, and where each road is cut."""
    roads = []
    for c in _roads(scene):
        try:
            roads.append((c, Line(c)))
        except Exception as e:
            print("traffic:", e)
    juncs = []
    for jo in _junction_objects(scene):
        J = Junction(jo)
        hits = []
        for c, line in roads:
            s, dist = line.nearest(J.at)
            if dist < 2.0:
                hits.append((c, line, s))
        if len(hits) < 1:
            continue
        # how far from the centre the roads must be cut so the crossing roads fit, plus the corner
        dirs = []
        for c, line, s in hits:
            for side in (-1, 1):
                if not line.cyclic and (s + side * 6.0 < 0.0 or s + side * 6.0 > line.length):
                    continue
                p, t, n = line.at(s + side * 6.0)
                u = (p - J.at); u.z = 0.0
                u = u.normalized() if u.length > 1e-6 else (t * side)
                dirs.append((c, line, s, side, u))
        if len(dirs) < 2:
            continue
        R = 0.0
        for a in dirs:
            for b in dirs:
                if a[0] is b[0]:
                    continue
                sin = abs(a[4].x * b[4].y - a[4].y * b[4].x)
                R = max(R, half_width(b[0].traffic_road) / max(0.5, sin))
        J.R = R + J.jp.corner * 0.6
        for c, line, s, side, u in dirs:
            sc = s + side * J.R
            p, t, n = line.at(sc)
            u = (p - J.at); u.z = 0.0
            u = u.normalized()
            J.arms.append({"road": c, "line": line, "s": sc, "side": side, "u": u, "p": p})
        J.arms.sort(key=lambda a: math.atan2(a["u"].y, a["u"].x))
        for i, a in enumerate(J.arms):
            a["index"] = i
            a["opposite"] = None
        # opposite arms (about in line) share their green
        for a in J.arms:
            best = min((b for b in J.arms if b is not a), key=lambda b: a["u"].dot(b["u"]), default=None)
            if best is not None and a["u"].dot(best["u"]) < -0.8:
                back = min((b for b in J.arms if b is not best), key=lambda b: best["u"].dot(b["u"]))
                if back is a:
                    a["opposite"] = best["index"]
        J.groups = []
        for a in J.arms:
            if any(a["index"] in g for g in J.groups):
                continue
            J.groups.append([a["index"]] + ([a["opposite"]] if a["opposite"] is not None else []))
        J.group_of = {i: gi for gi, g in enumerate(J.groups) for i in g}
        juncs.append(J)
    cuts = {c.name: [] for c, _ in roads}
    for J in juncs:
        done = set()
        for a in J.arms:
            key = (a["road"].name, round(a["s"] - a["side"] * J.R, 2))
            if key in done:
                continue
            done.add(key)
            s_c = a["s"] - a["side"] * J.R
            lo, hi = s_c - J.R, s_c + J.R
            cuts[a["road"].name].append((lo, hi, J))
    return roads, juncs, cuts


def pieces_of(line, cuts):
    """The stretches of a road outside its junctions: (a, b, end at a, end at b); an end is None (open
    or the road goes round) or (junction, arm)."""
    L = line.length
    cs = sorted(cuts, key=lambda c: c[0])
    if not cs:
        return [(0.0, L, None, None)]
    out = []
    if line.cyclic:
        for i, (lo, hi, J) in enumerate(cs):
            nlo, nhi, nJ = cs[(i + 1) % len(cs)]
            b = nlo if i + 1 < len(cs) else nlo + L
            out.append((hi, b, J, nJ))
        return out
    prev_hi, prev_J = 0.0, None
    for lo, hi, J in cs:
        if lo > prev_hi + 0.5:
            out.append((prev_hi, lo, prev_J, J))
        prev_hi, prev_J = hi, J
    if L > prev_hi + 0.5:
        out.append((prev_hi, L, prev_J, None))
    return out


def arm_at(J, road, s):
    """The arm of junction J that is road's end at s."""
    def gap(a):
        d = a["s"] - s
        if a["line"].cyclic:
            L = a["line"].length
            d = (d + L / 2) % L - L / 2
        return abs(d)
    return min((a for a in J.arms if a["road"] is road), key=gap, default=None)


# ---------------------------------------------------------------- building

def _root():
    col = bpy.data.collections.get(ROOT)
    if col is None:
        col = bpy.data.collections.new(ROOT)
        bpy.context.scene.collection.children.link(col)
    return col


def _owned(tag, kind):
    return [o for o in bpy.data.objects if o.get("traffic_owner") == tag and o.get("traffic_kind") == kind]


def _own_object(tag, kind, data, name=None):
    for o in _owned(tag, kind):
        old = o.data
        o.data = data
        if old is not None and old.users == 0 and isinstance(old, bpy.types.Mesh):
            bpy.data.meshes.remove(old)
        return o
    o = bpy.data.objects.new(name or "%s %s" % (tag, kind), data)
    _root().objects.link(o)
    o["traffic_owner"] = tag
    o["traffic_kind"] = kind
    o["traffic_road"] = tag
    return o


def _clear_owned(keep):
    """Remove generated objects whose (owner, kind) is not in keep."""
    for o in list(bpy.data.objects):
        tag, kind = o.get("traffic_owner"), o.get("traffic_kind")
        if tag is None or kind == "Car" or (tag, kind) in keep:
            continue
        data = o.data
        bpy.data.objects.remove(o)
        if isinstance(data, bpy.types.Mesh) and data.users == 0:
            bpy.data.meshes.remove(data)


def _samples(line, a, b):
    k = max(1, int(math.ceil((b - a) / STEP)))
    return [a + (b - a) * i / k for i in range(k + 1)]


def build_road(curve, line, pieces, juncs):
    r = curve.traffic_road
    half = half_width(r)
    pw, kb = r.pavement, r.kerb
    prof = [(-half - pw, 0.0, 2), (-half - pw, kb, 1), (-half, kb, 2), (-half, 0.0, 0), (half, 0.0, 2), (half, kb, 1),
            (half + pw, kb, 2), (half + pw, 0.0, 0)]
    if pw <= 0.0:
        prof = [(-half, kb, 2), (-half, 0.0, 0), (half, 0.0, 2), (half, kb, 0)]
    bm = bmesh.new()
    for a, b, ea, eb in pieces:
        rows = []
        for s in _samples(line, a, b):
            p, t, n = line.at(s)
            rows.append([bm.verts.new(p + n * o + Vector((0, 0, z))) for o, z, _ in prof])
        for i in range(len(rows) - 1):
            ra, rb = rows[i], rows[i + 1]
            for j in range(len(prof) - 1):
                f = bm.faces.new((ra[j], rb[j], rb[j + 1], ra[j + 1]))
                f.material_index = prof[j][2]
    lift = Vector((0, 0, 0.004))

    def strip(s0, s1, o, w):
        if s1 - s0 < 0.05:
            return
        prev = None
        for s in _samples(line, s0, s1):
            p, t, n = line.at(s)
            row = (bm.verts.new(p + n * (o - w / 2) + lift), bm.verts.new(p + n * (o + w / 2) + lift))
            if prev is not None:
                f = bm.faces.new((prev[0], row[0], row[1], prev[1]))
                f.material_index = 3
            prev = row

    lanes = lanes_of(r)
    # where lane lines stop: crossings, and the zebra and stop line before each junction
    blocked = [(cr.s - ZEBRA / 2 - STOP_BACK - 0.4, cr.s + ZEBRA / 2 + STOP_BACK + 0.4) for cr in r.crossings]
    zebras, stops = [], []
    for cr in r.crossings:
        zebras.append((cr.s - ZEBRA / 2, cr.s + ZEBRA / 2))
        for d in ((1,) if r.one_way else (1, -1)):
            stops.append((cr.s - ZEBRA / 2 - STOP_BACK if d > 0 else cr.s + ZEBRA / 2 + STOP_BACK, d))
    for a, b, ea, eb in pieces:
        for J, at_s, sgn in ((ea, a, 1), (eb, b, -1)):
            if J is None:
                continue
            if J.jp.signals:
                z0 = at_s if sgn > 0 else at_s - ZEBRA
                zebras.append((z0, z0 + ZEBRA))
                d_in = -sgn                         # lanes driving towards this junction
                if not (r.one_way and d_in < 0):
                    stops.append((at_s + sgn * (ZEBRA + STOP_BACK), d_in))
                blocked.append((at_s, at_s + sgn * (ZEBRA + STOP_BACK + 0.4)) if sgn > 0 else
                               (at_s - (ZEBRA + STOP_BACK + 0.4), at_s))
            else:
                blocked.append((at_s, at_s + 1.0) if sgn > 0 else (at_s - 1.0, at_s))

    def free(s0, s1):
        out, cur = [], s0
        for lo, hi in sorted(blocked):
            if hi <= cur or lo >= s1:
                continue
            if lo > cur:
                out.append((cur, lo))
            cur = max(cur, hi)
        if cur < s1:
            out.append((cur, s1))
        return out

    for a, b, ea, eb in pieces:
        def dashed(o, w, on=3.0, off=6.0):
            for x0, x1 in free(a, b):
                s = x0
                while s < x1:
                    strip(s, min(x1, s + on), o, w)
                    s += on + off

        def solid(o, w):
            for x0, x1 in free(a, b):
                strip(x0, x1, o, w)
        if not r.one_way:
            (solid if r.lanes > 1 else dashed)(0.0, 0.12)
        for d, k, o in lanes:
            if k < r.lanes - 1:
                nxt = [x for x in lanes if x[0] == d and x[1] == k + 1][0][2]
                dashed((o + nxt) / 2, 0.12)
    for z0, z1 in zebras:
        o = -half + 0.25
        while o + 0.5 <= half - 0.15:
            strip(z0, z1, o + 0.25, 0.5)
            o += 1.0
    for sl, d in stops:
        offs = [x[2] for x in lanes if x[0] == d]
        lo, hi = min(offs) - r.lane_width / 2, max(offs) + r.lane_width / 2
        strip(sl - 0.15, sl + 0.15, (lo + hi) / 2, hi - lo)
    me = bpy.data.meshes.new(curve.name + " Road")
    bm.to_mesh(me)
    bm.free()
    for mt in road_materials():
        me.materials.append(mt)
    return _own_object(curve.name, "Road", me, curve.name + " Road")


def _meet(p, dp, q, dq):
    """Where the line p + a dp meets q + b dq (in plan), or None."""
    den = dp.x * dq.y - dp.y * dq.x
    if abs(den) < 1e-6:
        return None
    w = q - p
    a = (w.x * dq.y - w.y * dq.x) / den
    return p + dp * a


def _bez(p0, c, p1, n=10):
    return [p0 * (1 - f) ** 2 + c * (2 * f * (1 - f)) + p1 * (f * f) for f in (i / n for i in range(n + 1))]


def build_junction(J):
    """The junction's own surface: asphalt between the arms, kerbed corners with pavement."""
    bm = bmesh.new()
    Z = Vector((0, 0, 1))
    m = len(J.arms)
    for a in J.arms:
        r = a["road"].traffic_road
        u = a["u"]
        right = Vector((u.y, -u.x, 0.0))
        h = half_width(r)
        p = a["p"].copy(); p.z = J.at.z
        a["kerb_r"], a["kerb_l"] = p + right * h, p - right * h
        a["out_r"], a["out_l"] = p + right * (h + r.pavement), p - right * (h + r.pavement)
        a["kerb_h"] = r.kerb
    ring = []
    for i, a in enumerate(J.arms):
        b = J.arms[(i + 1) % m]
        ring.append(a["kerb_r"])
        ring.append(a["kerb_l"])
        if m == 1:
            break
        # corner between this arm's left kerb and the next arm's right kerb (anticlockwise)
        c = _meet(a["kerb_l"], -a["u"], b["kerb_r"], -b["u"])
        if c is None or (c - J.at).length > 3 * J.R:
            c = (a["kerb_l"] + b["kerb_r"]) / 2
        kerb = _bez(a["kerb_l"], c, b["kerb_r"])
        ring.extend(kerb[1:-1])
        co = _meet(a["out_l"], -a["u"], b["out_r"], -b["u"])
        if co is None or (co - J.at).length > 3 * J.R:
            co = (a["out_l"] + b["out_r"]) / 2
        outer = _bez(a["out_l"], co, b["out_r"])
        kh = max(a["kerb_h"], b["kerb_h"])
        lo = [bm.verts.new(v) for v in kerb]
        hi = [bm.verts.new(v + Z * kh) for v in kerb]
        oh = [bm.verts.new(v + Z * kh) for v in outer]
        ol = [bm.verts.new(v) for v in outer]
        for k in range(len(kerb) - 1):
            for (x, y, mat) in ((lo, hi, 1), (hi, oh, 2), (oh, ol, 0)):
                f = bm.faces.new((x[k], x[k + 1], y[k + 1], y[k]))
                f.material_index = mat
    if len(ring) >= 3:
        f = bm.faces.new([bm.verts.new(v) for v in ring])
        f.material_index = 0
    bm.normal_update()
    me = bpy.data.meshes.new(J.ob.name + " Surface")
    bm.to_mesh(me)
    bm.free()
    for mt in road_materials():
        me.materials.append(mt)
    return _own_object(J.ob.name, "Junction", me, J.ob.name + " Surface")


def _signal_head(bm, base, face, across, with_walk=True):
    """A pole at base with a car signal looking along face and a walk signal looking across."""
    Z = Vector((0, 0, 1))
    _box(bm, base + Z * 1.6, (face, face.cross(Z), Z), (0.1, 0.1, 3.2), 0)
    side = face.cross(Z)
    head = base + Z * 2.75 + face * 0.18
    _box(bm, head, (face, side, Z), (0.22, 0.32, 0.92), 1)
    for i, mat in enumerate((2, 3, 4)):
        _quad(bm, head + face * 0.112 + Z * (0.28 - 0.28 * i), side, Z, 0.2, 0.2, mat)
    if with_walk:
        ph = base + Z * 2.15 + across * 0.14
        _box(bm, ph, (across, across.cross(Z), Z), (0.16, 0.26, 0.5), 1)
        for i, mat in enumerate((5, 6)):
            _quad(bm, ph + across * 0.082 + Z * (0.11 - 0.22 * i), across.cross(Z), Z, 0.18, 0.18, mat)


def _signal_object(tag, kind, bm, state_fn, scene):
    """Mesh + light states keyed over the scene's frames; state_fn(t) -> (cars, walkers)."""
    me = bpy.data.meshes.new("%s %s" % (tag, kind))
    bm.to_mesh(me)
    bm.free()
    for mt in signal_materials():
        me.materials.append(mt)
    ob = _own_object(tag, kind, me)
    if ob.animation_data:
        ob.animation_data_clear()
    fps = scene.render.fps / scene.render.fps_base
    keys = {k: [] for k in ("r", "a", "g", "pr", "pg")}
    prev = None
    for f in range(scene.frame_start - 1, scene.frame_end + 2):
        car, walk = state_fn((f - scene.frame_start) / fps)
        if (car, walk) != prev:
            vals = {"r": car == "R", "a": car == "A", "g": car == "G", "pr": walk == "R", "pg": walk == "G"}
            for k, v in vals.items():
                keys[k].append((float(f), 1.0 if v else 0.0))
            prev = (car, walk)
    for k in keys:
        ob[k] = 0.0
    _keys(ob, {('["%s"]' % k, 0): v for k, v in keys.items()}, constant=True)
    return ob


def build_signals(scene, roads, juncs):
    keep = set()
    Z = Vector((0, 0, 1))
    for curve, line in roads:
        r = curve.traffic_road
        half = half_width(r)
        for ci, cr in enumerate(r.crossings):
            if not cr.signals:
                continue
            bm = bmesh.new()
            for d in ((1,) if r.one_way else (1, -1)):
                sl = cr.s - ZEBRA / 2 - STOP_BACK - 0.4 if d > 0 else cr.s + ZEBRA / 2 + STOP_BACK + 0.4
                p, t, n = line.at(sl)
                fwd = t * d
                right = -n * d if r.drive == 'RIGHT' else n * d
                _signal_head(bm, p + right * (half + 0.45) + Z * r.kerb, -fwd, -right)
            tag = "%s crossing %d" % (curve.name, ci)
            _signal_object(tag, "Signals", bm, lambda t, cr=cr: signal_state(cr, t), scene)
            keep.add((tag, "Signals"))
    for J in juncs:
        if not J.jp.signals:
            continue
        for a in J.arms:
            r = a["road"].traffic_road
            if r.one_way and a["side"] * 1 > 0:
                continue                                 # one-way road leaving the junction: no traffic comes in
            u = a["u"]
            inward = -u
            right = Vector((inward.y, -inward.x, 0.0)) if r.drive == 'RIGHT' else Vector((-inward.y, inward.x, 0.0))
            p = a["p"] + u * (ZEBRA + STOP_BACK + 0.4)
            p.z = J.at.z
            bm = bmesh.new()
            _signal_head(bm, p + right * (half_width(r) + 0.45) + Z * r.kerb, u, -right)
            tag = "%s arm %d" % (J.ob.name, a["index"])
            n, g = len(J.groups), J.group_of[a["index"]]
            _signal_object(tag, "Signals", bm, lambda t, J=J, g=g, n=n: arm_state(J.jp, n, g, t), scene)
            keep.add((tag, "Signals"))
    return keep


def _keys(ob, curves, constant=False):
    """Key an object's channels: {(data path, index): [(frame, value), ...]}."""
    if ob.animation_data is None:
        ob.animation_data_create()
    act = ob.animation_data.action
    if act is None:
        act = bpy.data.actions.new(ob.name)
        ob.animation_data.action = act
    for (path, idx), kv in curves.items():
        if not kv:
            continue
        fc = act.fcurve_ensure_for_datablock(ob, path, index=idx)
        fc.keyframe_points.add(len(kv))
        fc.keyframe_points.foreach_set("co", [c for f, v in kv for c in (f, v)])
        fc.keyframe_points.foreach_set("interpolation", [0 if constant else 1] * len(kv))
        fc.update()


# ---------------------------------------------------------------- tracks: lanes and turns

class Track:
    """Something a car drives along: a lane of a road stretch, or a turn through a junction."""
    __slots__ = ("id", "kind", "length", "cyclic", "line", "a", "b", "d", "k", "off", "road", "start", "end",
                 "turns", "stops", "exit", "turn", "junction", "arm_in", "vmax", "pts", "acc", "siblings", "src",
                 "yield_to")

    def pos(self, s):
        """(point, direction of travel) at s."""
        if self.kind == "lane":
            sr = self.a + s if self.d > 0 else self.b - s
            p, t, n = self.line.at(sr)
            return p + n * self.off, t * self.d
        if s <= 0.0:
            return self.pts[0] + (self.pts[1] - self.pts[0]).normalized() * s, (self.pts[1] - self.pts[0]).normalized()
        i = min(len(self.acc) - 2, max(0, bisect.bisect_right(self.acc, s) - 1))
        seg = self.acc[i + 1] - self.acc[i]
        f = (s - self.acc[i]) / seg if seg > 1e-9 else 0.0
        d = self.pts[i + 1] - self.pts[i]
        d = d.normalized() if d.length > 1e-9 else Vector((1, 0, 0))
        if s > self.acc[-1]:
            return self.pts[-1] + d * (s - self.acc[-1]), d
        return self.pts[i].lerp(self.pts[i + 1], f), d


def _new_track(tracks, kind):
    t = Track()
    t.id, t.kind = len(tracks), kind
    t.cyclic, t.start, t.end, t.turns, t.stops, t.exit, t.turn, t.junction, t.arm_in = False, None, None, [], [], None, None, None, None
    t.siblings = {}
    t.yield_to = None
    t.vmax = 99.0
    tracks.append(t)
    return t


def make_tracks(roads, juncs, cuts):
    tracks = []
    incoming = {}            # (junction id, arm index) -> lane tracks coming in
    outgoing = {}
    for curve, line in roads:
        r = curve.traffic_road
        vmax = r.speed / 3.6
        for a, b, ea, eb in pieces_of(line, cuts[curve.name]):
            group = {}
            for d, k, off in lanes_of(r):
                t = _new_track(tracks, "lane")
                t.line, t.a, t.b, t.d, t.k, t.off, t.road = line, a, b, d, k, off, curve
                t.length = b - a
                t.vmax = vmax
                t.cyclic = line.cyclic and not cuts[curve.name]
                s_end, e_end = (b, eb) if d > 0 else (a, ea)
                s_beg, e_beg = (a, ea) if d > 0 else (b, eb)
                t.start = ("junction", e_beg, arm_at(e_beg, curve, s_beg)) if e_beg is not None else (
                    None if t.cyclic else ("open",))
                t.end = ("junction", e_end, arm_at(e_end, curve, s_end)) if e_end is not None else (
                    None if t.cyclic else ("open",))
                group.setdefault(d, {})[k] = t
                # mid-block crossings on this stretch
                for cr in r.crossings:
                    if not (a + 1.0 < cr.s < b - 1.0) or not cr.signals:
                        continue
                    ss = (cr.s - ZEBRA / 2 - STOP_BACK - 0.6 - a) if d > 0 else (b - (cr.s + ZEBRA / 2 + STOP_BACK + 0.6))
                    t.stops.append((ss, "signal", (lambda tt, cr=cr: signal_state(cr, tt)[0])))
                if t.end and t.end[0] == "junction":
                    J, arm = t.end[1], t.end[2]
                    incoming.setdefault((id(J), arm["index"]), []).append(t)
                    if J.jp.signals:
                        n, g = len(J.groups), J.group_of[arm["index"]]
                        t.stops.append((t.length - (ZEBRA + STOP_BACK + 0.6), "jsignal",
                                        ((lambda tt, far, J=J, g=g, n=n: arm_state(J.jp, n, g, tt, far)[0]), J,
                                         arm["index"])))
                    else:
                        t.stops.append((t.length - 1.0, "giveway", (J, arm["index"])))
                if t.start and t.start[0] == "junction":
                    J, arm = t.start[1], t.start[2]
                    outgoing.setdefault((id(J), arm["index"]), []).append(t)
            for d, ks in group.items():
                for k, t in ks.items():
                    t.siblings = ks
    # turns through each junction: from every lane coming in to the lanes going out of the other arms
    for J in juncs:
        for a in J.arms:
            ins = incoming.get((id(J), a["index"]), [])
            if not ins:
                continue
            n_in = max(t.k for t in ins) + 1
            for b in J.arms:
                if b is a:
                    continue
                outs = outgoing.get((id(J), b["index"]), [])
                if not outs:
                    continue
                n_out = max(t.k for t in outs) + 1
                for tin in ins:
                    p0, d0 = tin.pos(tin.length)
                    p3, d3 = outs[0].pos(0.0)
                    ang = math.atan2(d0.x * d3.y - d0.y * d3.x, d0.dot(d3))
                    turn = "S" if abs(ang) < 0.6 else ("L" if ang > 0 else "R")
                    if abs(ang) > 2.6:
                        continue                         # no U-turns
                    rhs = tin.road.traffic_road.drive == 'RIGHT'
                    near = (turn == "R") == rhs           # towards the kerb side
                    if n_in > 1 and turn != "S":
                        if near and tin.k != n_in - 1:
                            continue
                        if not near and tin.k != 0:
                            continue
                    k_out = (n_out - 1 if near else 0) if turn != "S" else min(tin.k, n_out - 1)
                    tout = next((t for t in outs if t.k == k_out), outs[0])
                    p3, d3 = tout.pos(0.0)
                    t = _new_track(tracks, "turn")
                    dist = (p3 - p0).length
                    h = dist * 0.42
                    c1, c2 = p0 + d0 * h, p3 - d3 * h
                    pts = [p0 * (1 - f) ** 3 + c1 * (3 * f * (1 - f) ** 2) + c2 * (3 * f * f * (1 - f)) + p3 * f ** 3
                           for f in (i / 24 for i in range(25))]
                    acc = [0.0]
                    for x, y in zip(pts, pts[1:]):
                        acc.append(acc[-1] + (y - x).length)
                    t.pts, t.acc, t.length = pts, acc, acc[-1]
                    t.turn, t.junction, t.arm_in, t.exit, t.src = turn, J, a["index"], tout, tin
                    radius = dist / max(0.2, 2 * math.sin(abs(ang) / 2)) if turn != "S" else 999.0
                    t.vmax = min(tin.vmax, max(4.0, math.sqrt(2.2 * radius)))
                    # turning across the oncoming lanes: give way to the opposite arm (it has green too)
                    t.yield_to = a["opposite"] if (turn != "S" and not near and J.jp.signals) else None
                    tin.turns.append(t)
    return tracks


# ---------------------------------------------------------------- cars

class Car:
    __slots__ = ("id", "track", "next", "s", "v", "a", "v0", "kind", "L", "W", "lc", "brake", "frames", "colour",
                 "next_check", "want", "stuck")


def _want(rng, tin):
    """Which way a car coming down tin wants to go at the junction ahead: 'L', 'S', 'R' or None."""
    kinds = sorted({t.turn for lane in (tin.siblings.values() or [tin]) for t in lane.turns})
    if not kinds:
        return None
    jp = (tin.turns or [t for lane in tin.siblings.values() for t in lane.turns])[0].junction.jp
    w = {"L": jp.left, "R": jp.right, "S": max(0.0, 1.0 - jp.left - jp.right)}
    return rng.choices(kinds, [w[k] + 1e-6 for k in kinds])[0]


def _match(tin, want):
    """The turn from lane tin that goes the wanted way (None: another lane goes there)."""
    return next((t for t in tin.turns if t.turn == want), None)


def _choose(rng, c):
    """On coming into a lane: where the car wants to go, and the turn that takes it there."""
    c.want = _want(rng, c.track)
    c.next = _match(c.track, c.want)
    c.stuck = 0.0


def simulate(scene, tracks, juncs, rng):
    """Drive the cars; returns every car with its frames: (frame, x, y, z, yaw, brake, ind_l, ind_r)."""
    fps = scene.render.fps / scene.render.fps_base
    f0, f1 = scene.frame_start, scene.frame_end
    sub = 2
    dt = 1.0 / fps / sub
    weights = [t[7] for t in CAR_TYPES]
    lanes = [t for t in tracks if t.kind == "lane"]
    entries = [t for t in lanes if t.start == ("open",)]
    t = -30.0
    t_end = (f1 - f0) / fps
    cars, done = [], []
    ids = [0]

    def new_car(track, s, v):
        c = Car()
        c.id = ids[0]; ids[0] += 1
        typ = rng.choices(CAR_TYPES, weights)[0]
        c.kind, c.L, c.W = typ[0], typ[1], typ[2]
        c.track, c.s, c.v, c.a = track, s, v, 0.0
        c.v0 = track.vmax * rng.uniform(0.88, 1.06)
        c.lc, c.brake, c.frames = None, False, []
        c.colour = rng.choice(COLOURS)
        c.next_check = t + rng.uniform(0.0, 1.0)
        _choose(rng, c)
        return c

    # the roads start with cars on them
    for tr in lanes:
        flow = tr.road.traffic_road.flow
        if flow <= 0:
            continue
        spacing = max(14.0, 0.5 * tr.vmax * 60.0 / flow)
        s = rng.uniform(2.0, spacing)
        while s < tr.length - 8.0:
            cars.append(new_car(tr, s, tr.vmax * 0.7))
            s += spacing * rng.uniform(0.7, 1.3)
    arrive = {tr.id: t + rng.expovariate(tr.road.traffic_road.flow / 60.0) for tr in entries
              if tr.road.traffic_road.flow > 0}

    on = {}
    merging = {}
    for tr in tracks:
        if tr.kind == "turn":
            merging.setdefault(tr.exit.id, []).append(tr)

    def sort_tracks():
        on.clear()
        for c in cars:
            on.setdefault(c.track.id, []).append(c)
            if c.lc is not None and c.lc["moving"] and c.lc["from"] is not c.track:
                on.setdefault(c.lc["from"].id, []).append(c)

    def ahead_on(track, c, base, s_from):
        """Nearest car on track ahead of s_from; distance counted from c's centre plus base."""
        best, bd = None, 1e9
        for o in on.get(track.id, ()):
            if o is c:
                continue
            ds = o.s - s_from
            if track.cyclic:
                ds %= track.length
            elif ds < 0.0 or (ds == 0.0 and o.id < c.id):
                continue
            if base + ds < bd:
                best, bd = o, base + ds
        return best, bd

    def leader(c, track=None, s=None):
        track = track or c.track
        s = c.s if s is None else s
        best, bd = ahead_on(track, c, 0.0, s)
        rem = track.length - s
        if best is None and not track.cyclic and rem < 120.0:
            nxt = c.next if track.kind == "lane" else track.exit
            if nxt is not None:
                group = track.turns if track.kind == "lane" else [nxt]
                for g in group:                          # all turns from this lane start in the same place
                    for o in on.get(g.id, ()):
                        if o is c or (g is not nxt and o.s > 8.0):
                            continue
                        if rem + o.s < bd:
                            best, bd = o, rem + o.s
                if best is None and track.kind == "lane" and nxt.exit is not None:
                    o, d_ = ahead_on(nxt.exit, c, rem + nxt.length, 0.0)
                    if o is not None:
                        best, bd = o, d_
        if track.kind == "turn":                     # turns that end in the same lane: the one nearer the end leads
            mine = track.length - s
            for g in merging.get(track.exit.id, ()):
                if g is track:
                    continue
                for o in on.get(g.id, ()):
                    d_ = mine - (g.length - o.s)
                    if 0.0 <= d_ < bd:
                        best, bd = o, d_
        if best is None:
            return None, 1e9
        return best, bd - (c.L + best.L) / 2

    def behind_on(track, c, s):
        best, bd = None, 1e9
        for o in on.get(track.id, ()):
            if o is c:
                continue
            ds = s - o.s
            if track.cyclic:
                ds %= track.length
            elif ds < 0.0:
                continue
            if ds < bd:
                best, bd = o, ds
        return (best, bd - (c.L + best.L) / 2) if best else (None, 1e9)

    def idm(v, v0, gap, dv):
        ss = GAP0 + max(0.0, v * HEADWAY + v * dv / (2 * math.sqrt(ACC * DEC)))
        return ACC * (1 - (v / max(0.1, v0)) ** 4 - (ss / max(0.1, gap)) ** 2)

    step = 0
    while t <= t_end + 1e-9:
        sort_tracks()
        # arrivals at open road ends
        for tr in entries:
            ta = arrive.get(tr.id)
            if ta is None or t < ta:
                continue
            last = min(on.get(tr.id, ()), key=lambda o: o.s, default=None)
            if last is None or last.s - last.L / 2 > 12.0 + last.v * 1.0:
                v = tr.vmax if last is None else min(tr.vmax, last.v + 1.0)
                cars.append(new_car(tr, -2.5, v))
                arrive[tr.id] = t + max(1.5, rng.expovariate(tr.road.traffic_road.flow / 60.0))
        sort_tracks()
        # which arms have cars in each junction; without lights one arm at a time goes, in turn
        inside = {id(J): set() for J in juncs}           # arms with cars in the junction
        crossing = {}                                     # (junction, arm) -> cars going straight or near
        coming = {}                                       # (junction, arm) -> cars about to come in
        far_in, far_wait = {}, {}                         # turning across: in the junction / at the line
        for c in cars:
            tr = c.track
            if tr.kind == "turn":
                inside[id(tr.junction)].add(tr.arm_in)
                if tr.yield_to is None:
                    crossing.setdefault((id(tr.junction), tr.arm_in), []).append(c)
                elif tr.yield_to is not None and c.s < 0.8 * tr.length:
                    far_in.setdefault((id(tr.junction), tr.arm_in), []).append(c)
            elif tr.end and tr.end[0] == "junction":
                rem = tr.length - (c.s + c.L / 2)
                if c.next is not None and c.next.yield_to is None and rem < c.v * 6.0 + 10.0 and \
                        (c.v > 1.0 or rem < 2.0) and c.a > -1.0:
                    coming.setdefault((id(tr.end[1]), tr.end[2]["index"]), []).append(c)
                if c.next is not None and c.next.yield_to is not None and rem < 3.0:
                    far_wait.setdefault((id(tr.end[1]), tr.end[2]["index"]), []).append(c)
        for J in juncs:
            if J.jp.signals or J.holder is None:
                continue
            near = {c.track.end[2]["index"] for c in cars if c.track.kind == "lane" and c.track.end
                    and c.track.end[0] == "junction" and c.track.end[1] is J
                    and c.track.length - (c.s + c.L / 2) < 6.0}
            if J.holder not in inside[id(J)]:
                others = near - {J.holder}
                if J.holder not in near or (others and t - J.since > 8.0):
                    if J.holder in near:
                        J.banned, J.ban_until = J.holder, t + 4.0
                    J.holder = None
        changing = [c for c in cars if c.lc is not None]

        def lc_clash(c, tr, t2):
            """Someone else moving into or out of these lanes near c."""
            return any(o is not c and (o.lc["to"] in (tr, t2) or o.lc["from"] in (tr, t2)) and abs(o.s - c.s) < 15.0
                       for o in changing)

        # lane changes to the lane that turns where the car wants to go
        for c in cars:
            tr = c.track
            if tr.kind != "lane" or c.lc is not None or c.want is None or c.next is not None or t < c.next_check:
                continue
            rem = tr.length - c.s
            if rem > 250.0 or rem < 10.0:
                continue
            c.next_check = t + 0.5
            ks = [k2 for k2, t2 in tr.siblings.items() if _match(t2, c.want)]
            if not ks:
                continue
            k2 = tr.k + (1 if min(ks, key=lambda k: abs(k - tr.k)) > tr.k else -1)
            t2 = tr.siblings.get(k2)
            if t2 is None:
                continue
            nd, ng = leader(c, t2, c.s)
            fo, fg = behind_on(t2, c, c.s)
            if ng < max(6.0, c.v * 0.8) or fg < max(5.0, (fo.v if fo else 0.0) * 0.9) or lc_clash(c, tr, t2):
                continue
            c.lc = {"from": tr, "to": t2, "t0": t, "moving": False}
            changing.append(c)
        sort_tracks()
        # lane changes: pass a slow car, then move back towards the kerb
        for c in cars:
            tr = c.track
            if tr.kind != "lane" or c.lc is not None or t < c.next_check or len(tr.siblings) < 2:
                continue
            c.next_check = t + 1.0
            rem = tr.length - c.s
            if (not tr.cyclic and tr.end != ("open",) and rem < 70.0) or c.v < 3.0:
                continue
            if any(0.0 < ss - c.s < 45.0 for ss, kind, _ in tr.stops):
                continue
            nl = len(tr.siblings)
            ld, lg = leader(c)
            options = []
            if ld is not None and lg < 35.0 and ld.v < 0.9 * c.v0 and tr.k > 0:
                options.append(tr.k - 1)
            if tr.k < nl - 1 and (ld is None or lg > 50.0 or ld.v > c.v0 * 0.95):
                options.append(tr.k + 1)
            if c.want is not None:                       # keep to lanes that go where it wants
                options = [k2 for k2 in options if k2 in tr.siblings and _match(tr.siblings[k2], c.want)]
                if c.next is not None and rem < 150.0:
                    options = []
            for k2 in options:
                t2 = tr.siblings.get(k2)
                if t2 is None:
                    continue
                nd, ng = leader(c, t2, c.s)
                fo, fg = behind_on(t2, c, c.s)
                if ng < max(12.0, c.v * 1.2) or fg < max(9.0, (fo.v if fo else 0.0) * 1.2):
                    continue
                if k2 < tr.k and nd is not None and nd.v < (ld.v if ld else 99) + 1.0:
                    continue
                if lc_clash(c, tr, t2):
                    continue
                if rng.random() < 0.5:
                    c.lc = {"from": tr, "to": t2, "t0": t, "moving": False}
                    changing.append(c)
                    break
        sort_tracks()
        # accelerations
        for c in cars:
            tr = c.track
            v0 = min(c.v0, tr.vmax) if tr.kind == "turn" else c.v0
            if tr.kind == "lane" and c.next is not None and c.next.turn != "S":
                v0 = min(v0, math.sqrt(c.next.vmax ** 2 + 2 * 1.6 * max(0.0, tr.length - c.s)))
            acc = idm(c.v, v0, 1e9, 0.0)
            if tr.kind == "lane" and c.next is None and tr.end and tr.end[0] == "junction":
                if c.v < 0.3 and tr.length - (c.s + c.L / 2) < 30.0 and c.lc is None:
                    c.stuck += 1.0 / fps / sub
                    if c.stuck > 4.0 and tr.turns:       # could not get over: go where this lane goes
                        c.next = rng.choice(tr.turns)
                        c.want = c.next.turn
                if c.next is None:
                    acc = min(acc, idm(c.v, v0, max(0.05, tr.length - 1.0 - (c.s + c.L / 2)), c.v))
            tracks_now = [tr] + ([c.lc["from"]] if c.lc is not None and c.lc["moving"] and c.lc["from"] is not tr else [])
            for tk in tracks_now:
                o, g = leader(c, tk, c.s)
                if o is not None:
                    acc = min(acc, idm(c.v, v0, g, c.v - o.v))
            for ss, kind, what in tr.stops:
                gap = ss - (c.s + c.L / 2)
                if gap > 120.0:
                    continue
                if kind == "signal":
                    if gap < -0.5:
                        continue
                    st = what(t)
                    if st == "G" or (st == "A" and c.v * c.v / (2 * 3.5) > gap + 1.0):
                        continue
                elif kind == "jsignal":
                    fn, J, arm = what
                    to_box = tr.length - (c.s + c.L / 2)     # until it is in the junction it keeps looking
                    if to_box < -0.2:
                        continue
                    past = gap < -0.5
                    far = c.next is not None and c.next.yield_to is not None
                    st = fn(t, far)
                    go = past or st == "G" or (st == "A" and c.v * c.v / (2 * 3.5) > gap + 1.0)
                    mine = J.group_of[arm]
                    wait = bool({J.group_of[x] for x in inside[id(J)]} - {mine})
                    opp_arm = J.arms[arm]["opposite"]
                    if not far and opp_arm is not None and far_in.get((id(J), opp_arm)) and not past:
                        wait = True                      # someone from across is turning in front: let them
                    if far:
                        opp = (id(J), c.next.yield_to)
                        clear = not coming.get(opp) and not crossing.get(opp) and not far_in.get(opp) and \
                            not (far_wait.get(opp) and c.next.yield_to < arm)
                        if not clear:
                            wait = True                  # wait for a gap in the oncoming traffic
                        elif st == "A" and gap < 3.0:
                            go = True                    # at amber, the one waiting at the line goes
                    if c.next is not None:               # do not block the junction: room beyond it?
                        o, _ = ahead_on(c.next.exit, c, 0.0, 0.0)
                        if o is not None and o.s - o.L / 2 < c.L + 2.5 and o.v < 2.0:
                            wait = True
                    if go and not wait:
                        continue
                    if past:
                        gap = to_box - 0.3
                else:
                    to_box = tr.length - (c.s + c.L / 2)
                    if to_box < -0.2:
                        continue
                    J, arm = what
                    if J.holder == arm:
                        continue
                    if J.holder is None and (J.banned != arm or t >= J.ban_until) and not inside[id(J)] - {arm}:
                        if gap < 25.0:
                            J.holder, J.since = arm, t
                            continue
                    gap = min(gap, to_box - 0.3) if gap < -0.5 else gap
                acc = min(acc, idm(c.v, v0, max(0.05, gap + GAP0 - 0.3), c.v))
            c.a = max(-8.0, acc)
        gone = []
        for c in cars:
            v = max(0.0, c.v + c.a * dt)
            c.s += (c.v + v) / 2 * dt
            c.v = v
            if c.lc is not None:
                lc = c.lc
                if not lc["moving"] and t >= lc["t0"] + LC_SIGNAL:
                    lc["moving"] = True                  # moves over along the road, not on the spot
                    lc["s0"], lc["dist"] = c.s, max(12.0, c.v * LC_MOVE)
                    c.track = lc["to"]
                    c.next = _match(c.track, c.want)
                if lc["moving"] and "done" not in lc and c.s - lc["s0"] >= lc["dist"]:
                    lc["done"] = t
                if "done" in lc and t >= lc["done"] + 0.6:
                    c.lc = None
            tr = c.track
            if tr.cyclic:
                c.s %= tr.length
            elif c.s > tr.length:
                if tr.kind == "lane" and c.next is not None:
                    c.s -= tr.length
                    c.track = c.next
                    c.next = None
                    c.lc = None
                elif tr.kind == "turn":
                    c.s -= tr.length
                    c.track = tr.exit
                    _choose(rng, c)
                elif tr.end == ("open",) and c.s - c.L / 2 > tr.length + 1.0:
                    gone.append(c)
            on_ = c.a < -0.6 or c.v < 0.5
            off = c.a > -0.15 and c.v > 0.8
            c.brake = True if on_ else (False if off else c.brake)
        for c in gone:
            cars.remove(c)
            done.append(c)
        # record at frames
        if step % sub == 0 and t >= -1e-9:
            frame = f0 + int(round(t * fps))
            for c in cars:
                pos, fwd = c.track.pos(c.s)
                il = ir = 0.0
                blink = 1.0 if ((t * BLINK * 2) % 2) < 1 else 0.0
                yaw_extra = 0.0
                if c.lc is not None:
                    pa, _ = c.lc["from"].pos(c.s)
                    pb, _ = c.lc["to"].pos(c.s)
                    x = (c.s - c.lc["s0"]) / c.lc["dist"] if c.lc["moving"] else -1.0
                    e = 0.0 if x < 0 else (1.0 if x > 1 else x * x * (3 - 2 * x))
                    pos = pa.lerp(pb, e)
                    if 0.0 <= x <= 1.0:
                        de = 6 * x * (1 - x) / c.lc["dist"]       # sideways per metre along
                        left = Vector((-fwd.y, fwd.x, 0.0))
                        yaw_extra = math.atan((pb - pa).dot(left) * de)
                    side_left = (pb - pa).dot(Vector((-fwd.y, fwd.x, 0.0))) > 0
                    il, ir = (blink, 0.0) if side_left else (0.0, blink)
                turn = None
                if c.track.kind == "turn" and c.track.turn != "S" and c.s < 0.85 * c.track.length:
                    turn = c.track.turn
                elif c.track.kind == "lane" and c.next is not None and c.next.turn != "S" and \
                        c.track.length - c.s < 45.0:
                    turn = c.next.turn
                if turn == "L":
                    il, ir = blink, 0.0
                elif turn == "R":
                    il, ir = 0.0, blink
                yaw = math.atan2(fwd.y, fwd.x) + yaw_extra
                c.frames.append((frame, pos.x, pos.y, pos.z, yaw, 1.0 if c.brake else 0.0, il, ir, c.track.id))
        t += dt
        step += 1
    return [c for c in done + cars if c.frames]


def build_cars(scene, tracks, juncs, seed, lights):
    col = bpy.data.collections.get("Traffic Cars")
    if col is None:
        col = bpy.data.collections.new("Traffic Cars")
        _root().children.link(col)
    for o in list(col.objects):
        act = o.animation_data.action if o.animation_data else None
        bpy.data.objects.remove(o)
        if act is not None and act.users == 0:
            bpy.data.actions.remove(act)
    rng = random.Random(seed * 7919 + 17)
    cars = simulate(scene, tracks, juncs, rng)
    for c in cars:
        ob = bpy.data.objects.new("car %03d" % c.id, car_mesh(c.kind))
        col.objects.link(ob)
        ob.color = (*c.colour, 1.0)
        ob["traffic_kind"] = "Car"
        ob["lights"] = 1.0 if lights else 0.0
        for k in ("brake", "ind_l", "ind_r"):
            ob[k] = 0.0
        fr = c.frames
        ob.location = fr[0][1:4]
        ob.rotation_euler = (0, 0, fr[0][4])
        yaws, prev = [], None
        for f in fr:
            y = f[4]
            if prev is not None:
                while y - prev > math.pi:
                    y -= 2 * math.pi
                while y - prev < -math.pi:
                    y += 2 * math.pi
            yaws.append(y); prev = y
        curves = {("location", 0): [(f[0], f[1]) for f in fr], ("location", 1): [(f[0], f[2]) for f in fr],
                  ("location", 2): [(f[0], f[3]) for f in fr],
                  ("rotation_euler", 2): [(f[0], y) for f, y in zip(fr, yaws)]}
        _keys(ob, curves)
        steps = {}
        for i, name in ((5, "brake"), (6, "ind_l"), (7, "ind_r")):
            kv, pv = [], None
            for f in fr:
                if f[i] != pv:
                    kv.append((float(f[0]), f[i])); pv = f[i]
            steps[('["%s"]' % name, 0)] = kv
        first, last = fr[0][0], fr[-1][0]
        vis = []
        if first > scene.frame_start:
            vis.append((float(first - 1), 1.0))
        vis.append((float(first), 0.0))
        if last < scene.frame_end:
            vis.append((float(last + 1), 1.0))
        steps[("hide_render", 0)] = vis
        steps[("hide_viewport", 0)] = vis
        _keys(ob, steps, constant=True)
    col["traffic_cars"] = len(cars)
    LAST["cars"] = cars
    LAST["tracks"] = tracks
    return col, cars


def rebuild_all(scene=None):
    """Build every road, junction, light and car of the scene again."""
    global _BUSY
    if _BUSY:
        return None
    scene = scene or bpy.context.scene
    _BUSY = True
    try:
        roads, juncs, cuts = layout(scene)
        keep = set()
        for curve, line in roads:
            build_road(curve, line, pieces_of(line, cuts[curve.name]), juncs)
            curve["traffic_length"] = line.length
            keep.add((curve.name, "Road"))
        for J in juncs:
            build_junction(J)
            keep.add((J.ob.name, "Junction"))
        keep |= build_signals(scene, roads, juncs)
        _clear_owned(keep)
        tracks = make_tracks(roads, juncs, cuts)
        seed = sum(c.traffic_road.seed for c, _ in roads)
        lights = any(c.traffic_road.lights for c, _ in roads)
        build_cars(scene, tracks, juncs, seed, lights)
        LAST["juncs"] = juncs
        return roads, juncs
    finally:
        _BUSY = False


def rebuild(curve):
    """(Kept for callers that rebuild one road: the whole network is built.)"""
    return rebuild_all(bpy.context.scene)


def remove_road(curve):
    curve.traffic_road.enabled = False
    rebuild_all(bpy.context.scene)


# ---------------------------------------------------------------- operators and panel

def _road_curve(context):
    ob = context.active_object
    if ob is None:
        return None
    if ob.type == 'CURVE':
        return ob
    name = ob.get("traffic_owner")
    c = bpy.data.objects.get(name) if name else None
    return c if c is not None and c.type == 'CURVE' else None


def _junction(context):
    ob = context.active_object
    if ob is not None and ob.type == 'EMPTY' and ob.traffic_junction.enabled:
        return ob
    name = ob.get("traffic_owner") if ob else None
    j = bpy.data.objects.get(name) if name else None
    return j if j is not None and j.type == 'EMPTY' and j.traffic_junction.enabled else None


def junction_point(scene, near, reach=20.0):
    """Where roads near a point meet: a crossing of two centre lines, or a road end on another road."""
    roads = []
    for c in _roads(scene):
        try:
            roads.append(Line(c))
        except Exception:
            pass
    cands = []
    for i, la in enumerate(roads):
        for lb in roads[i + 1:]:
            for x in range(len(la.P) - 1):
                a0, a1 = la.P[x], la.P[x + 1]
                if (a0.xy - near.xy).length > reach + STEP * 2:
                    continue
                for y in range(len(lb.P) - 1):
                    b0, b1 = lb.P[y], lb.P[y + 1]
                    p = _meet(a0, a1 - a0, b0, b1 - b0)
                    if p is None:
                        continue
                    fa = (p - a0).dot(a1 - a0) / max(1e-9, (a1 - a0).length_squared)
                    fb = (p - b0).dot(b1 - b0) / max(1e-9, (b1 - b0).length_squared)
                    if -1e-6 <= fa <= 1 + 1e-6 and -1e-6 <= fb <= 1 + 1e-6:
                        cands.append(Vector((p.x, p.y, (a0.z + b0.z) / 2)))
    for la in roads:                        # a road ending on (or near) another road
        if la.cyclic:
            continue
        for end in (la.P[0], la.P[-1]):
            if (end.xy - near.xy).length > reach:
                continue
            for lb in roads:
                if lb is la:
                    continue
                s, d = lb.nearest(end)
                if d < 15.0:
                    p, t, n = lb.at(s)
                    cands.append(p)
            ends = [e for l2 in roads if l2 is not la and not l2.cyclic for e in (l2.P[0], l2.P[-1])
                    if (e.xy - end.xy).length < 3.0]
            if ends:
                cands.append(sum(ends + [end], Vector()) / (len(ends) + 1))
    if not cands:
        return None
    return min(cands, key=lambda p: (p.xy - near.xy).length)


class TRAFFIC_OT_new_road(bpy.types.Operator):
    """Turn the selected curve into a street with lanes, kerbs, pavements and cars"""
    bl_idname = "traffic.new_road"
    bl_label = "New Road"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        ob = context.active_object
        return ob is not None and ob.type == 'CURVE'

    def execute(self, context):
        global _BUSY
        _BUSY = True
        for ob in context.selected_objects:
            if ob.type == 'CURVE':
                ob.traffic_road.enabled = True
        _BUSY = False
        try:
            rebuild_all(context.scene)
        except Exception as e:
            self.report({'ERROR'}, str(e))
            return {'CANCELLED'}
        return {'FINISHED'}


class TRAFFIC_OT_update(bpy.types.Operator):
    """Build the roads, junctions and lights and drive the cars again (after moving curves or changing
    the frames)"""
    bl_idname = "traffic.update"
    bl_label = "Update Traffic"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        rebuild_all(context.scene)
        return {'FINISHED'}


class TRAFFIC_OT_remove_road(bpy.types.Operator):
    """Remove the road, its lights and cars (the curve stays)"""
    bl_idname = "traffic.remove_road"
    bl_label = "Remove Road"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        c = _road_curve(context)
        return c is not None and c.traffic_road.enabled

    def execute(self, context):
        remove_road(_road_curve(context))
        return {'FINISHED'}


class TRAFFIC_OT_add_crossing(bpy.types.Operator):
    """Add a pedestrian crossing with traffic lights where the 3D cursor is"""
    bl_idname = "traffic.add_crossing"
    bl_label = "Add Crossing at Cursor"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        c = _road_curve(context)
        return c is not None and c.traffic_road.enabled

    def execute(self, context):
        global _BUSY
        curve = _road_curve(context)
        line = Line(curve)
        s, _ = line.nearest(context.scene.cursor.location)
        s = min(max(s, ZEBRA + 8.0), max(ZEBRA + 8.0, line.length - ZEBRA - 8.0))
        _BUSY = True
        try:
            cr = curve.traffic_road.crossings.add()
            cr.s = s
        finally:
            _BUSY = False
        rebuild_all(context.scene)
        return {'FINISHED'}


class TRAFFIC_OT_remove_crossing(bpy.types.Operator):
    """Remove this crossing"""
    bl_idname = "traffic.remove_crossing"
    bl_label = "Remove Crossing"
    bl_options = {'REGISTER', 'UNDO'}
    index: IntProperty()

    def execute(self, context):
        curve = _road_curve(context)
        if curve is None:
            return {'CANCELLED'}
        curve.traffic_road.crossings.remove(self.index)
        rebuild_all(context.scene)
        return {'FINISHED'}


def add_junction(context, at):
    global _BUSY
    p = junction_point(context.scene, at)
    if p is None:
        return None
    ob = bpy.data.objects.new("Junction", None)
    ob.empty_display_type = 'CIRCLE'
    ob.empty_display_size = 3.0
    ob.rotation_euler.x = math.pi / 2
    _root().objects.link(ob)
    ob.location = p
    _BUSY = True
    ob.traffic_junction.enabled = True
    _BUSY = False
    rebuild_all(context.scene)
    return ob


class TRAFFIC_OT_add_junction(bpy.types.Operator):
    """Make a junction where roads cross or meet, near the 3D cursor: cars turn left and right there,
    with traffic lights"""
    bl_idname = "traffic.add_junction"
    bl_label = "Add Junction at Cursor"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        ob = add_junction(context, context.scene.cursor.location)
        if ob is None:
            self.report({'WARNING'}, "No roads cross or meet near the 3D cursor")
            return {'CANCELLED'}
        for o in context.selected_objects:
            o.select_set(False)
        ob.select_set(True)
        context.view_layer.objects.active = ob
        return {'FINISHED'}


class TRAFFIC_OT_remove_junction(bpy.types.Operator):
    """Remove this junction (the roads run through again)"""
    bl_idname = "traffic.remove_junction"
    bl_label = "Remove Junction"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return _junction(context) is not None

    def execute(self, context):
        bpy.data.objects.remove(_junction(context))
        rebuild_all(context.scene)
        return {'FINISHED'}


class TRAFFIC_PT_road(bpy.types.Panel):
    bl_label = "Traffic"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "Traffic"

    def draw(self, context):
        lay = self.layout
        jo = _junction(context)
        if jo is not None:
            j = jo.traffic_junction
            lay.label(text="Junction", icon='CON_TRACKTO')
            col = lay.column(align=True)
            col.prop(j, "signals")
            if j.signals:
                col.prop(j, "green"); col.prop(j, "arrow"); col.prop(j, "walk"); col.prop(j, "offset")
            col = lay.column(align=True)
            col.label(text="Turning")
            col.prop(j, "left"); col.prop(j, "right")
            lay.prop(j, "corner")
            row = lay.row(align=True)
            row.operator("traffic.update", icon='FILE_REFRESH')
            row.operator("traffic.remove_junction", icon='TRASH', text="")
            return
        curve = _road_curve(context)
        if curve is None:
            lay.label(text="Select a curve to make a road")
            lay.operator("traffic.add_junction", icon='ADD')
            return
        r = curve.traffic_road
        if not r.enabled:
            lay.operator("traffic.new_road", icon='AUTO')
            return
        col = lay.column(align=True)
        col.prop(r, "lanes"); col.prop(r, "one_way"); col.prop(r, "drive", expand=True)
        col = lay.column(align=True)
        col.prop(r, "lane_width"); col.prop(r, "pavement"); col.prop(r, "kerb")
        col = lay.column(align=True)
        col.prop(r, "speed"); col.prop(r, "flow"); col.prop(r, "lights"); col.prop(r, "seed")
        cars = bpy.data.collections.get("Traffic Cars")
        lay.label(text="%.0f m; %d cars in the scene" % (curve.get("traffic_length", 0.0),
                                                         cars.get("traffic_cars", 0) if cars else 0))
        box = lay.box()
        box.label(text="Crossings")
        for i, cr in enumerate(r.crossings):
            row = box.row(align=True)
            row.prop(cr, "s", text="")
            row.prop(cr, "signals", text="", icon='LIGHT')
            row.operator("traffic.remove_crossing", text="", icon='X').index = i
            if cr.signals:
                row = box.row(align=True)
                row.prop(cr, "green"); row.prop(cr, "walk"); row.prop(cr, "offset")
        box.operator("traffic.add_crossing", icon='ADD')
        lay.operator("traffic.add_junction", icon='ADD')
        row = lay.row(align=True)
        row.operator("traffic.update", icon='FILE_REFRESH')
        row.operator("traffic.remove_road", icon='TRASH', text="")


CLASSES = (TrafficCrossing, TrafficRoad, TrafficJunction, TRAFFIC_OT_new_road, TRAFFIC_OT_update,
           TRAFFIC_OT_remove_road, TRAFFIC_OT_add_crossing, TRAFFIC_OT_remove_crossing, TRAFFIC_OT_add_junction,
           TRAFFIC_OT_remove_junction, TRAFFIC_PT_road)


def register():
    for c in CLASSES:
        bpy.utils.register_class(c)
    bpy.types.Object.traffic_road = PointerProperty(type=TrafficRoad)
    bpy.types.Object.traffic_junction = PointerProperty(type=TrafficJunction)


def unregister():
    del bpy.types.Object.traffic_junction
    del bpy.types.Object.traffic_road
    for c in reversed(CLASSES):
        bpy.utils.unregister_class(c)
