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
APPROACH = 1.6                  # metres before the kerb where waiting people fall into step to stop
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
        _material("Traffic Signal Arrow", (0.0, 0.06, 0.03), 0.2, [("ar", 3.0)], (0.05, 1.0, 0.45)),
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

_PENDING = {"scene": None}


def _rebuild_later():
    sc = _PENDING["scene"]
    _PENDING["scene"] = None
    try:
        if sc is not None:
            rebuild_all(sc)
    except Exception as e:
        print("traffic:", e)
    return None


def _upd(self, context):
    """A setting changed: build again. In the interface several changes made together (or a slider
    being dragged) are built once, a moment later."""
    if _BUSY:
        return
    if bpy.app.background:
        try:
            rebuild_all(context.scene)
        except Exception as e:
            print("traffic:", e)
        return
    if _PENDING["scene"] is None:
        bpy.app.timers.register(_rebuild_later, first_interval=0.4)
    _PENDING["scene"] = context.scene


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
    surface: BoolProperty(name="Road Surface", default=True, update=_upd,
                          description="Build asphalt and markings along the line (off: only the cars, on your own street)")
    people: FloatProperty(name="People", default=4.0, min=0.0, soft_max=40.0, update=_upd,
                          description="People walking on each pavement, per 100 m (they need walkers: Add People)")
    cross: FloatProperty(name="Crossing", default=0.5, min=0.0, max=1.0, subtype='FACTOR', update=_upd,
                         description="Share of people who cross at each crossing they pass")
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
    across get a short green of their own; the groups take turns. People crossing an arm get their
    green man with the cars driving alongside them.
    Returns (cars, walkers); far: for the cars turning across."""
    arrow = jp.arrow + AMBER + ALL_RED if jp.arrow > 0 else 0.0
    slot = jp.green + AMBER + ALL_RED + arrow
    own = n_groups < 2                     # walkers only get a phase of their own with one group
    walk = jp.walk + PED_CLEAR if (jp.walk > 0 and own) else 0.0
    cyc = n_groups * slot + walk
    x = (t + jp.offset) % cyc
    x0 = g * slot

    def phase(a, length):
        return "G" if a <= x < a + length else ("A" if a + length <= x < a + length + AMBER else "R")
    car = phase(x0, jp.green)
    if far and jp.arrow > 0 and car == "R":
        car = phase(x0 + jp.green + AMBER + ALL_RED, jp.arrow)
    w = "R"
    if jp.walk > 0:
        if own:
            w = "G" if n_groups * slot <= x < n_groups * slot + jp.walk else "R"
        else:
            # walkers crossing this arm go with the traffic alongside them: while the other groups
            # have green (cars turning in give way to them)
            span = min(jp.walk, jp.green - 2.0)
            for h in range(n_groups):
                if h != g and h * slot <= x < h * slot + span:
                    w = "G"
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


def build_road(curve, line, pieces, juncs, extra=()):
    """The street surface: carriageway, kerbs, pavements, markings. extra: walk-line crossings on it,
    (s, half length along the road, with lights)."""
    r = curve.traffic_road
    if not r.surface:
        me = bpy.data.meshes.new(curve.name + " Road")
        return _own_object(curve.name, "Road", me, curve.name + " Road")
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
    for s_x, zh, lit in extra:
        zebras.append((s_x - zh, s_x + zh))
        blocked.append((s_x - zh - STOP_BACK - 0.4, s_x + zh + STOP_BACK + 0.4))
        if lit:
            for d in ((1,) if r.one_way else (1, -1)):
                stops.append((s_x - zh - STOP_BACK if d > 0 else s_x + zh + STOP_BACK, d))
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


def _signal_head(bm, base, face, across, with_walk=True, arrow=0):
    """A pole at base with a car signal looking along face and a walk signal looking across.
    arrow: +1 / -1 adds a green arrow for turning across, pointing to the drivers' left / right."""
    Z = Vector((0, 0, 1))
    _box(bm, base + Z * 1.6, (face, face.cross(Z), Z), (0.1, 0.1, 3.2), 0)
    side = face.cross(Z)
    head = base + Z * 2.75 + face * 0.18
    _box(bm, head, (face, side, Z), (0.22, 0.32, 0.92), 1)
    for i, mat in enumerate((2, 3, 4)):
        _quad(bm, head + face * 0.112 + Z * (0.28 - 0.28 * i), side, Z, 0.2, 0.2, mat)
    if arrow:
        # a small box beside the green lamp, on the side the turn goes, with an arrow on it
        drv_left = -side                                  # seen by the driver facing the signal
        a_c = head - Z * 0.28 + drv_left * (arrow * 0.3)
        _box(bm, a_c, (face, side, Z), (0.2, 0.26, 0.26), 1)
        c = a_c + face * 0.102
        d = drv_left * arrow
        tip, back = c + d * 0.09, c - d * 0.07
        vs = [bm.verts.new(v) for v in (tip, c + Z * 0.07, c - Z * 0.07)]
        bm.faces.new(vs).material_index = 7
        _quad(bm, (c + back) / 2, d, Z, 0.08, 0.04, 7)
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
    keys = {k: [] for k in ("r", "a", "g", "pr", "pg", "ar")}
    prev = None
    for f in range(scene.frame_start - 1, scene.frame_end + 2):
        st = state_fn((f - scene.frame_start) / fps)
        car, walk = st[0], st[1]
        arw = len(st) > 2 and st[2]
        if (car, walk, arw) != prev:
            vals = {"r": car == "R", "a": car == "A", "g": car == "G", "pr": walk == "R", "pg": walk == "G",
                    "ar": bool(arw)}
            for k, v in vals.items():
                keys[k].append((float(f), 1.0 if v else 0.0))
            prev = (car, walk, arw)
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
            arrow = (1 if r.drive == 'RIGHT' else -1) if (J.jp.arrow > 0 and a.get("opposite") is not None) else 0
            _signal_head(bm, p + right * (half_width(r) + 0.45) + Z * r.kerb, u, -right, arrow=arrow)
            tag = "%s arm %d" % (J.ob.name, a["index"])
            n, g = len(J.groups), J.group_of[a["index"]]
            def state(t, J=J, g=g, n=n):
                car, walk = arm_state(J.jp, n, g, t)
                far = arm_state(J.jp, n, g, t, True)[0]
                return car, walk, far == "G" and car != "G"
            _signal_object(tag, "Signals", bm, state, scene)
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


def _keys_flat(ob, chans):
    """Key an object's channels from float32 (frame, value) buffers: [(data path, index, bytes, constant)]."""
    if ob.animation_data is None:
        ob.animation_data_create()
    act = ob.animation_data.action
    if act is None:
        act = bpy.data.actions.new(ob.name)
        ob.animation_data.action = act
    for path, idx, buf, constant in chans:
        n = len(buf) // 8
        if not n:
            continue
        fc = act.fcurve_ensure_for_datablock(ob, path, index=idx)
        fc.keyframe_points.add(n)
        fc.keyframe_points.foreach_set("co", memoryview(buf).cast('f'))
        fc.keyframe_points.foreach_set("interpolation", [0 if constant else 1] * n)
        fc.update()


def _native_keys(frames, steps, scene):
    """The keyframe channels of one car or person from the C++ module, or None without it."""
    native = _native()
    if native is None or not hasattr(native, "keys"):
        return None
    return native.keys(frames, steps, scene.frame_start, scene.frame_end)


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
                for ci, cr in enumerate(r.crossings):
                    if not (a + 1.0 < cr.s < b - 1.0):
                        continue
                    ss = (cr.s - ZEBRA / 2 - STOP_BACK - 0.6 - a) if d > 0 else (b - (cr.s + ZEBRA / 2 + STOP_BACK + 0.6))
                    key = ("c", curve.name, ci)
                    if cr.signals:
                        t.stops.append((ss, "signal", ((lambda tt, cr=cr: signal_state(cr, tt)[0]), key)))
                    else:
                        t.stops.append((ss + STOP_BACK - 0.5, "zebra", key))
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


def _native_description(scene, tracks, juncs, peds=None):
    """The network (and the walkers) as plain data for the C++ simulation (`_viz_traffic`)."""
    jidx = {id(J): i for i, J in enumerate(juncs)}
    lines, lidx = [], {}
    keys, roads = {}, {}

    def kid(k):
        return keys.setdefault(k, len(keys))

    def road_of(curve):
        return roads.setdefault(curve.name, len(roads))

    def flat(vs):
        return [x for v in vs for x in (v[0], v[1], v[2])]

    def line_of(L):
        if id(L) not in lidx:
            lidx[id(L)] = len(lines)
            lines.append({"cyclic": int(L.cyclic), "length": L.length, "S": L.S,
                          "P": flat(L.P), "T": flat(L.T), "N": flat(L.N)})
        return lidx[id(L)]

    def end(e):
        if e is None:
            return 0, -1, -1
        if e[0] == "open":
            return 1, -1, -1
        return 2, jidx[id(e[1])], e[2]["index"]

    td = []
    for t in tracks:
        d = {"lane": int(t.kind == "lane"), "length": t.length, "vmax": t.vmax, "cyclic": int(t.cyclic),
             "turns": [x.id for x in t.turns], "exit": t.exit.id if t.exit is not None else -1}
        if t.kind == "lane":
            d.update(line=line_of(t.line), a=t.a, b=t.b, d=t.d, k=t.k, off=t.off, flow=t.road.traffic_road.flow,
                     road=road_of(t.road))
            d["start_kind"], d["start_j"], d["start_arm"] = end(t.start)
            d["end_kind"], d["end_j"], d["end_arm"] = end(t.end)
            d["siblings"] = [x for k, tr in t.siblings.items() for x in (k, tr.id)]
            stops = []
            for ss, kind, what in t.stops:
                if kind == "signal":
                    ref = what[0].__defaults__[0]
                    if hasattr(ref, "cycle"):            # a drawn traffic light (walk line crossing)
                        stops.append({"ss": ss, "kind": 4, "cycle": ref.cycle, "walk": ref.walk,
                                      "offset": ref.offset, "key": kid(what[1])})
                    else:
                        stops.append({"ss": ss, "kind": 0, "green": ref.green, "walk": ref.walk,
                                      "offset": ref.offset, "key": kid(what[1])})
                elif kind == "zebra":
                    stops.append({"ss": ss, "kind": 1, "key": kid(what)})
                elif kind == "jsignal":
                    _J, g, n = what[0].__defaults__
                    stops.append({"ss": ss, "kind": 2, "junction": jidx[id(what[1])], "arm": what[2], "n": n, "g": g})
                else:
                    stops.append({"ss": ss, "kind": 3, "junction": jidx[id(what[0])], "arm": what[1]})
            d["stops"] = stops
        else:
            d.update(turn=t.turn, junction=jidx[id(t.junction)], arm_in=t.arm_in,
                     yield_to=t.yield_to if t.yield_to is not None else -1, pts=flat(t.pts), acc=t.acc)
        td.append(d)
    jd = []
    for J in juncs:
        jp = J.jp
        n = len(J.arms)
        jd.append({"signals": int(jp.signals), "left": jp.left, "right": jp.right, "green": jp.green,
                   "arrow": jp.arrow, "walk": jp.walk, "offset": jp.offset,
                   "group_of": [J.group_of.get(i, 0) for i in range(n)],
                   "opposite": [a["opposite"] if a["opposite"] is not None else -1 for a in J.arms],
                   "keys": [kid(("j", id(J), i)) for i in range(n)],
                   "at": flat([J.at]), "R": J.R, "arm_u": flat([a["u"] for a in J.arms]),
                   "arm_p": flat([a["p"] for a in J.arms]),
                   "arm_half": [half_width(a["road"].traffic_road) for a in J.arms],
                   "arm_side": [a["side"] for a in J.arms]})
    pd = None
    if peds is not None:
        xrefs, xidx = [], {}

        def xref(key, ref, arm, road=None, cx=None):
            k = kid(key)
            if cx is not None:
                tag = ("w", id(cx))
            else:
                tag = ("x", k)
            if tag in xidx:
                return xidx[tag]
            if cx is not None:
                lp = cx["light"].traffic_light if cx["light"] is not None else None
                x = {"kind": 2, "key": k, "has_light": int(lp is not None), "in": cx["in"], "out": cx["out"],
                     "s_road": cx["s_road"], "zh": cx["zh"], "road": road_of(cx["road"])}
                if lp is not None:
                    x.update(cycle=lp.cycle, lwalk=lp.walk, loffset=lp.offset, spacing=lp.spacing)
                if cx["junction"]:
                    x.update(jx_junction=jidx[id(cx["junction"][0])], jx_arm=cx["junction"][1]["index"])
            elif key[0] == "j":
                x = {"kind": 1, "key": k, "junction": jidx[id(ref)], "arm": arm["index"]}
            else:
                x = {"kind": 0, "key": k, "signals": int(ref.signals), "s": ref.s, "green": ref.green,
                     "walk": ref.walk, "offset": ref.offset, "road": road}
            xidx[tag] = len(xrefs)
            xrefs.append(x)
            return xidx[tag]

        pavs = []
        for w in peds.walks:
            r = w.road.traffic_road
            ea = (jidx[id(w.end_a[0])], w.end_a[1]["index"]) if w.end_a else (-1, -1)
            eb = (jidx[id(w.end_b[0])], w.end_b[1]["index"]) if w.end_b else (-1, -1)
            pavs.append({"road": road_of(w.road), "line": line_of(w.line), "other": w.other.id, "side": w.side,
                         "a": w.a, "b": w.b, "half": w.half, "pw": w.pw, "kerb": w.kerb,
                         "dens": r.people / 100.0, "cross": r.cross, "cyclic": int(w.cyclic),
                         "end_a_j": ea[0], "end_a_arm": ea[1], "end_b_j": eb[0], "end_b_arm": eb[1],
                         "crossings": [x for s_c, key, ref, arm in w.crossings
                                       for x in (s_c, xref(key, ref, arm, road_of(w.road)))]})
        widx = {id(wl): i for i, wl in enumerate(peds.lines)}
        wls = []
        for wl in peds.lines:
            m = wl.wp.direction
            wls.append({"line": line_of(wl.line), "direction": 1 if m == "FORWARD" else (-1 if m == "BACKWARD" else 0),
                        "width": wl.width, "dens": wl.wp.people / 100.0, "cyclic": int(wl.cyclic),
                        "crossings": [xref(cx["key"], None, None, cx=cx) for cx in wl.crossings],
                        "links_a": [x for o, s_, dd in wl.links["a"] for x in (widx[id(o)], s_, dd)],
                        "links_b": [x for o, s_, dd in wl.links["b"] for x in (widx[id(o)], s_, dd)]})
        ends = [x for (jid, arm, side), (w, end) in peds.ends.items()
                for x in (jidx[jid], arm, ord(side), w.id * 2 + (1 if end == "b" else 0))]
        pd = {"fps": peds.fps, "xrefs": xrefs, "pavs": pavs, "wlines": wls, "ends": ends,
              "types": [{"speed": ty["speed"], "n": ty["n"], "idle": int(ty["idle"] is not None),
                         "idle_n": ty["idle_n"], "idle_step": ty["idle_step"], "prog": ty["prog"],
                         "together": ty["together"]} for ty in peds.types]}
    return {"fps": scene.render.fps / scene.render.fps_base, "f0": scene.frame_start, "f1": scene.frame_end,
            "consts": {"ACC": ACC, "DEC": DEC, "GAP0": GAP0, "HEADWAY": HEADWAY, "AMBER": AMBER,
                       "ALL_RED": ALL_RED, "PED_CLEAR": PED_CLEAR, "LC_SIGNAL": LC_SIGNAL, "LC_MOVE": LC_MOVE,
                       "BLINK": BLINK, "ZEBRA": ZEBRA, "APPROACH": APPROACH},
            "car_weights": [ty[7] for ty in CAR_TYPES], "car_L": [ty[1] for ty in CAR_TYPES],
            "car_W": [ty[2] for ty in CAR_TYPES], "n_colours": len(COLOURS),
            "lines": lines, "tracks": td, "juncs": jd, "peds": pd, "n_keys": len(keys)}


def _native():
    """The C++ simulation, unless BLENDERVIZ_TRAFFIC_PYTHON is set (to compare)."""
    import os
    if os.environ.get("BLENDERVIZ_TRAFFIC_PYTHON"):
        return None
    try:
        import _viz_traffic
    except ImportError:
        return None
    return _viz_traffic


def simulate(scene, tracks, juncs, rng, peds=None):
    """Drive the cars; returns every car with its frames: (frame, x, y, z, yaw, brake, ind_l, ind_r).
    Uses the C++ version when there are no walkers (same results, much faster)."""
    native = _native()
    if native is None:
        return _simulate_py(scene, tracks, juncs, rng, peds)
    ped_rng = None
    if peds is not None:
        ped_rng = random.Random()
        ped_rng.setstate(peds.rng_state)
    desc = _native_description(scene, tracks, juncs, peds)
    cars, walkers = native.simulate(desc, rng, ped_rng)
    if peds is not None:
        peds.peds, peds.done = [], []
        for pid, typ, frames in walkers:
            p = Ped()
            p.id, p.typ, p.frames = pid, typ, frames
            peds.done.append(p)
    out = []
    for cid, ti, ci, frames in cars:
        c = Car()
        c.id = cid
        typ = CAR_TYPES[ti]
        c.kind, c.L, c.W = typ[0], typ[1], typ[2]
        c.colour = COLOURS[ci]
        c.frames = frames
        c.track = tracks[frames[-1][8]]
        out.append(c)
    return out


def _simulate_py(scene, tracks, juncs, rng, peds=None):
    """Drive the cars (Python); returns every car with its frames: (frame, x, y, z, yaw, brake, ind_l, ind_r)."""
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
        zon = peds.on_zebra if peds is not None else {}
        zwant = peds.want if peds is not None else {}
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
            if tr.kind == "turn" and zon.get(("j", id(tr.junction), tr.exit.start[2]["index"])):
                gz = tr.length - (c.s + c.L / 2) - 0.4
                if gz > -0.5:
                    acc = min(acc, idm(c.v, v0, max(0.05, gz + GAP0 - 0.3), c.v))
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
                    fn, key = what
                    st = fn(t)
                    if (st == "G" or (st == "A" and c.v * c.v / (2 * 3.5) > gap + 1.0)) and not zon.get(key):
                        continue
                elif kind == "zebra":                    # no lights: stop for people on it or waiting to cross
                    if gap < -0.5:
                        continue
                    if not zon.get(what) and not (zwant.get(what) and c.v * c.v / (2 * 3.0) < gap + 0.5):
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
                    if zon.get(("j", id(J), arm)) or (c.next is not None and
                                                       zon.get(("j", id(J), c.next.exit.start[2]["index"]))):
                        wait = True                      # people still on the crossing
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
        if peds is not None:
            peds.step(t, dt, cars)
        # record at frames
        if step % sub == 0 and t >= -1e-9:
            frame = f0 + int(round(t * fps))
            if peds is not None:
                peds.record(frame, t)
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


# ---------------------------------------------------------------- pedestrians

class Walk:
    """One side of a road stretch: the pavement people walk along."""
    __slots__ = ("road", "line", "a", "b", "side", "half", "pw", "kerb", "cyclic", "end_a", "end_b", "crossings",
                 "other", "id")

    def point(self, s, u):
        """On the pavement at s, u metres in from the kerb (u < 0: on the road)."""
        p, t, n = self.line.at(s)
        z = self.kerb if u >= 0.0 else 0.0
        return p + n * (self.side * (self.half + u)) + Vector((0, 0, z))

    def u_range(self):
        return 0.35, max(0.4, self.pw - 0.45)

    def band(self, d):
        """Keep right: the kerb half when the kerb is on the walker's right."""
        lo, hi = self.u_range()
        if hi - lo < 0.9:
            return lo, hi
        mid = (lo + hi) / 2
        return (lo, mid - 0.1) if d * self.side > 0 else (mid + 0.1, hi)

    def right_sign(self, d):
        return -1.0 if d * self.side > 0 else 1.0


def make_walks(roads, juncs, cuts):
    """Pavements of every road stretch, their crossings, and how they meet at junction corners."""
    walks, ends = [], {}
    for curve, line in roads:
        r = curve.traffic_road
        if r.pavement < 0.6:
            continue
        for a, b, ea, eb in pieces_of(line, cuts[curve.name]):
            pair = []
            for side in (1, -1):
                w = Walk()
                w.id = len(walks)
                w.road, w.line, w.a, w.b, w.side = curve, line, a, b, side
                w.half, w.pw, w.kerb = half_width(r), r.pavement, r.kerb
                w.cyclic = line.cyclic and not cuts[curve.name]
                w.end_a = (ea, arm_at(ea, curve, a)) if ea is not None else None
                w.end_b = (eb, arm_at(eb, curve, b)) if eb is not None else None
                w.crossings = []
                for ci, cr in enumerate(r.crossings):
                    if a + 1.0 < cr.s < b - 1.0:
                        w.crossings.append((cr.s, ("c", curve.name, ci), cr, None))
                for J, s_at, sg in ((ea, a, 1), (eb, b, -1)):
                    if J is not None and J.jp.signals and J.jp.walk > 0:
                        arm = arm_at(J, curve, s_at)
                        w.crossings.append((s_at + sg * ZEBRA / 2, ("j", id(J), arm["index"]), J, arm))
                walks.append(w)
                pair.append(w)
                for J, arm, end in ((ea, w.end_a and w.end_a[1], "a"), (eb, w.end_b and w.end_b[1], "b")):
                    if J is None:
                        continue
                    # which side of the arm this pavement is on, looking out of the junction
                    sign = arm["side"]
                    armside = "L" if side == sign else "R"
                    ends[(id(J), arm["index"], armside)] = (w, end)
            pair[0].other, pair[1].other = pair[1], pair[0]
    return walks, ends


def _corner(J, arm_a, side_a, arm_b, side_b, u_a, u_b, p0, p1):
    """A curve round a junction corner from p0 (on arm_a) to p1 (on arm_b)."""
    def kerb_line(arm, side, u):
        ua = arm["u"]
        right = Vector((ua.y, -ua.x, 0.0))
        h = half_width(arm["road"].traffic_road) + u
        p = arm["p"] + (right * h if side == "R" else -right * h)
        return p, -ua
    pa, da = kerb_line(arm_a, side_a, u_a)
    pb, db = kerb_line(arm_b, side_b, u_b)
    c = _meet(pa, da, pb, db)
    if c is None or (c - J.at).length > 3 * J.R:
        c = (p0 + p1) / 2
    c = Vector((c.x, c.y, (p0.z + p1.z) / 2))
    return _bez(p0, c, p1, 10)


class Ped:
    __slots__ = ("id", "typ", "walk", "s", "dir", "u", "v", "walked", "path", "acc", "ps", "wait", "key", "then",
                 "standing", "t_stand", "frames", "on_road", "face", "gone", "ut", "vb", "slot", "goal")


def keep_right(w, d, rng):
    """Where on the pavement someone walking way d keeps: their right-hand half (the kerb side when
    the kerb is on their right), so people coming the other way pass them."""
    lo, hi = w.band(d)
    return rng.uniform(lo, hi)


def _path(pts):
    acc = [0.0]
    for x, y in zip(pts, pts[1:]):
        acc.append(acc[-1] + (y - x).length)
    return pts, acc


def _along(pts, acc, s):
    s = min(max(s, 0.0), acc[-1])
    i = min(len(acc) - 2, max(0, bisect.bisect_right(acc, s) - 1))
    seg = acc[i + 1] - acc[i]
    f = (s - acc[i]) / seg if seg > 1e-9 else 0.0
    d = pts[i + 1] - pts[i]
    d.z = 0.0
    return pts[i].lerp(pts[i + 1], f), (d.normalized() if d.length > 1e-9 else Vector((1, 0, 0)))


def ped_types():
    """The people who walk the streets: every walker baked in the file, with a standing motion of the
    same person when one is baked (else they stand still in a step of their walk)."""
    import viz_people_paths as PP
    try:
        import viz_people_places as PL
        stands = PL.actor_types("STAND")
    except Exception:
        stands = []
    out = []
    for w in PP.walker_types():
        prog_ob = PP.progress_of(w)
        prog = [v.co.x for v in prog_ob.data.vertices] if prog_ob is not None else None
        n = int(w.get("people_frames", 0))
        if n < 2:
            continue
        if not prog or prog[-1] < 0.2:
            stride = w.get("people_speed", 1.3) * n / 30.0
            prog = [stride * i / n for i in range(n + 1)]
        idle = next((a for a in stands if a.get("people_person") == w.get("people_person")
                     and "wait" in a.get("people_motion", "").lower()), None) or \
            next((a for a in stands if a.get("people_person") == w.get("people_person")), None)
        out.append({"walk": w, "idle": idle, "prog": prog, "n": n, "speed": float(w.get("people_speed", 1.3)),
                    "together": [prog[i] for i in together_frames(w, n)],
                    "idle_n": int(idle.get("people_frames", 0)) if idle else 0,
                    "idle_step": int(idle.get("people_step", 2)) if idle else 2})
    return out


def together_frames(w, n):
    """The frames of a walk cycle where the feet are closest together (every step has one): a walker
    stops on one of them, so the switch to the standing motion doesn't jump."""
    got = w.get("people_together2")
    if got is not None and len(got) >= 1:
        return [int(i) for i in got]
    obs = sorted((o for o in w.all_objects if o.type == 'MESH'), key=lambda o: o.name)[:n]
    spread = []
    for o in obs:
        me = o.data
        co = [0.0] * (3 * len(me.vertices))
        me.vertices.foreach_get("co", co)
        zs = co[2::3]
        if not zs:
            spread.append(1e9)
            continue
        low = min(zs) + 0.06
        xs = [co[3 * i] for i, z in enumerate(zs) if z < low]
        ys = [co[3 * i + 1] for i, z in enumerate(zs) if z < low]
        spread.append(max(max(xs) - min(xs), max(ys) - min(ys)))
    m = len(spread)
    if m < 3:
        return [0]
    lo, hi = min(spread), max(spread)
    out = []
    for i in range(m):                         # local minima well below the widest stride
        win = [spread[(i + d) % m] for d in range(-3, 4)]
        if spread[i] == min(win) and spread[i] < lo + 0.4 * (hi - lo):
            if not out or i - out[-1] > 3:
                out.append(i)
    out = out or [min(range(m), key=lambda i: spread[i])]
    try:
        w["people_together2"] = out
    except Exception:
        pass
    return out


def _stop_goal(walked, rest, cycle, together):
    """Where the walk cycle should be when someone `rest` metres from their stop gets there: the
    nearest 'feet together' phase, so they reach it in step."""
    end = walked + rest
    best = None
    for ph in together:
        for c in (-1, 0, 1):
            g = (end // cycle + c) * cycle + ph
            if best is None or abs(g - end) < abs(best - end):
                best = g
    return best


class PedSim:
    """People walking the pavements, crossing at zebras: they wait at the kerb for the green man (or,
    at a zebra without lights, until the cars have stopped or are far enough off)."""

    def __init__(self, scene, roads, juncs, walks, ends, types, rng, fps, lines=()):
        self.rng_state = rng.getstate()           # for the C++ simulation, which starts over
        self.walks, self.ends, self.types, self.rng, self.fps = walks, ends, types, rng, fps
        self.lines = list(lines)
        self.juncs = {id(J): J for J in juncs}
        self.peds, self.done = [], []
        self.on_zebra = {}            # crossing key -> people on the road part of it
        self.want = {}                # crossing key -> people waiting at its kerbs
        self.queue = {}               # (crossing key, side) -> how many wait there (for rows)
        self.ids = 0
        self.arrive = {}
        for w in walks:
            dens = w.road.traffic_road.people / 100.0
            if dens <= 0 or not types:
                continue
            n = int(round((w.b - w.a) * dens))
            for i in range(n):
                self.peds.append(self.new_ped(w, rng.uniform(w.a, w.b), rng.choice((1, -1)), -30.0))
            for end, sg in (("a", 1), ("b", -1)):
                if (w.end_a if end == "a" else w.end_b) is None and not w.cyclic:
                    self.arrive[(w.id, end)] = rng.expovariate(dens * 1.3 / 2.0) - 30.0
        self.line_arrive = {}
        for wl in self.lines:
            dens = wl.wp.people / 100.0
            if dens <= 0 or not types:
                continue
            for i in range(int(round(wl.line.length * dens))):
                self.peds.append(self.new_ped(wl, rng.uniform(0.0, wl.line.length), self.line_dir(wl), -30.0))
            for end in ("a", "b"):
                if not wl.cyclic and not wl.links[end] and self.enters(wl, end):
                    self.line_arrive[(wl, end)] = rng.expovariate(dens * 1.3 / 2.0) - 30.0

    def line_dir(self, wl):
        m = wl.wp.direction
        return 1 if m == "FORWARD" else (-1 if m == "BACKWARD" else self.rng.choice((1, -1)))

    def enters(self, wl, end):
        m = wl.wp.direction
        return m == "BOTH" or (m == "FORWARD" and end == "a") or (m == "BACKWARD" and end == "b")

    def new_ped(self, w, s, d, t):
        p = Ped()
        p.id = self.ids; self.ids += 1
        p.typ = self.rng.randrange(len(self.types))
        ty = self.types[p.typ]
        p.walk, p.s, p.dir = w, s, d
        p.u = p.ut = keep_right(w, d, self.rng)
        p.v = p.vb = ty["speed"] * self.rng.uniform(0.92, 1.08)
        p.walked = self.rng.uniform(0.0, ty["prog"][-1])
        p.path = None
        p.standing, p.t_stand, p.frames, p.on_road, p.gone = False, 0.0, [], False, False
        p.key = None
        p.face = None
        p.slot = None
        p.goal = None
        return p

    # -- signals and zebras

    def walk_light(self, key, ref, arm, t):
        if key[0] == "w":
            return "G" if ref["light"] is None else light_state(ref["light"].traffic_light, t)[1]
        if key[0] == "c":
            return "G" if not ref.signals else signal_state(ref, t)[1]
        J = ref
        return arm_state(J.jp, len(J.groups), J.group_of[arm["index"]], t)[1]

    def time_left(self, key, ref, arm, t):
        """Seconds of green man left."""
        for k in range(1, 120):
            if self.walk_light(key, ref, arm, t + 0.5 * k) != "G":
                return 0.5 * (k - 1)
        return 60.0

    def may_cross(self, p, t, cars):
        key, ref, arm = p.key
        across = p.acc[p.wait + 2] - p.acc[p.wait] if p.wait + 2 < len(p.acc) else 8.0
        if key[0] == "w" and ref["light"] is None:
            # a zebra on a drawn walk line: go when no car is too close to stop
            for c in cars:
                tr = c.track
                if tr.kind != "lane" or tr.road is not ref["road"]:
                    continue
                sr = (tr.a + c.s) if tr.d > 0 else (tr.b - c.s)
                d_ = (ref["s_road"] - sr) * tr.d - c.L / 2 - ref["zh"]
                if -(c.L + 2 * ref["zh"] + 0.5) < d_ <= 0.0:
                    return False
                if 0.0 < d_ < c.v * c.v / (2 * 3.0) + 2.0 and c.v > 0.5:
                    return False
            return True
        if key[0] == "c" and not ref.signals:
            # a zebra without lights: go when no car is too close to stop
            w = p.walk
            for c in cars:
                tr = c.track
                if tr.kind != "lane" or tr.road is not w.road:
                    continue
                sr = (tr.a + c.s) if tr.d > 0 else (tr.b - c.s)
                d_ = (ref.s - sr) * tr.d - c.L / 2 - ZEBRA / 2
                if -(c.L + ZEBRA + 0.5) < d_ <= 0.0:
                    return False                         # a car on the zebra
                if 0.0 < d_ < c.v * c.v / (2 * 3.0) + 2.0 and c.v > 0.5:
                    return False                         # one too close to stop
            return True
        if self.walk_light(key, ref, arm, t) != "G":
            return False
        if key[0] == "j":
            J = ref
            for c in cars:
                tr = c.track
                if tr.kind == "turn" and tr.junction is J and tr.exit.start[2] is arm and \
                        tr.length - (c.s + c.L / 2) < 4.0:
                    return False                         # a car about to turn in over the crossing
                if tr.kind == "lane" and tr.start and tr.start[0] == "junction" and tr.start[1] is J and \
                        tr.start[2] is arm and c.s - c.L / 2 < ZEBRA + 0.5:
                    return False                         # one just driving out over it
                if tr.kind == "lane" and tr.end and tr.end[0] == "junction" and tr.end[1] is J and \
                        tr.end[2] is arm and c.s + c.L / 2 > tr.length - ZEBRA - 0.5:
                    return False                         # one going in over it
        return self.time_left(key, ref, arm, t) + PED_CLEAR >= across / max(0.5, p.v)

    # -- moving

    def start_crossing(self, p, s_c, key, ref, arm, t):
        w, o = p.walk, p.walk.other
        rng = self.rng
        side = (key, w.side)
        taken = self.queue.setdefault(side, set())
        idx = next(i for i in range(64) if i not in taken)
        taken.add(idx)
        row, j = divmod(idx, 3)                          # three abreast, then rows behind
        off = -w.side * (0.25 + 0.55 * j) + rng.uniform(-0.05, 0.05)   # keep right on the zebra
        sk = s_c + off
        cur = w.point(p.s, p.u)
        kerb = w.point(sk, 0.3 + 0.55 * row)
        p.slot = (side, idx, (sk, 0.3 + 0.55 * row))
        edge = w.point(sk, -0.15)
        edge2 = o.point(sk, -0.15)
        kerb2 = o.point(sk, 0.3)
        d2 = p.dir if rng.random() < 0.7 else -p.dir
        u2 = keep_right(o, d2, rng)
        s2 = sk + d2 * 1.5
        exitp = o.point(s2, u2)
        back = o.point(sk, min(max(u2, 1.5), max(0.4, o.pw - 0.45)))   # behind anyone waiting there
        # come up behind the people already waiting, then step forward into the free place
        u_app = min(max(1.4, 0.3 + 0.55 * row + 0.6), max(0.4, w.pw - 0.45))
        app = [w.point(p.s, u_app), w.point(sk, u_app)] if u_app > 0.3 + 0.55 * row + 0.3 else []
        pts = [cur] + app + [kerb, edge, edge2, kerb2, back, exitp]
        p.path, p.acc = _path(pts)
        p.ps, p.wait = 0.0, 1 + len(app)
        p.key = (key, ref, arm)
        p.then = ("walk", o, s2, d2, u2)
        p.face = (edge2 - edge).normalized()
        self.want[key] = self.want.get(key, 0) + 1

    def start_corner(self, p, J, arm, armside):
        if armside == "L":
            nb = J.arms[(arm["index"] + 1) % len(J.arms)]; nside = "R"
        else:
            nb = J.arms[(arm["index"] - 1) % len(J.arms)]; nside = "L"
        target = self.ends.get((id(J), nb["index"], nside))
        if target is None or nb is arm:
            p.dir = -p.dir                               # nowhere to go: turn back
            return
        w2, end = target
        u2 = min(max(0.35, p.u), max(0.4, w2.pw - 0.45))
        s2 = w2.a if end == "a" else w2.b
        d2 = 1 if end == "a" else -1
        p0 = p.walk.point(p.s, p.u)
        p1 = w2.point(s2, u2)
        pts = _corner(J, arm, armside, nb, nside, p.u, u2, p0, p1)
        p.path, p.acc = _path(pts)
        p.ps, p.wait, p.key = 0.0, None, None
        p.then = ("walk", w2, s2, d2, u2)
        p.ut = keep_right(w2, d2, self.rng)

    def give_way(self, lst, obstacles, dt):
        """People on one pavement: step aside for someone coming the other way, someone slower or a
        group waiting at the kerb, or slow down behind them when there is no room; drift back to
        their own side once past."""
        ents = [(q.s, q.u, q.v, q.dir, q) for q in lst] + [(s_, u_, 0.0, 0, None) for s_, u_ in obstacles]
        for p in lst:
            w = p.walk
            lo, hi = w.u_range()
            blocker, bd = None, 9.0
            for e in ents:
                if e[4] is p:
                    continue
                ds = (e[0] - p.s) * p.dir
                look = 2.0 if e[3] == p.dir else 3.2
                if 0.0 < ds < look and abs(e[1] - p.u) < 0.6 and ds < bd:
                    if e[3] == p.dir and e[2] >= p.vb - 0.02:
                        continue                         # going the same way, as fast: no matter
                    blocker, bd = e, ds
            p.v = p.vb
            if blocker is not None:
                qs, qu, qv, qd, q = blocker
                right = w.right_sign(p.dir)
                moved = False
                for side in (right, -right):
                    u2 = qu + side * 0.7
                    if lo <= u2 <= hi and not any(e[4] is not p and e[4] is not q and abs(e[0] - p.s) < 2.5
                                                  and abs(e[1] - u2) < 0.5 for e in ents):
                        p.ut, moved = u2, True
                        break
                if not moved:
                    p.v = min(p.vb, qv) if qd == p.dir else 0.4       # behind them, or squeeze past
            elif hi - lo >= 0.9:
                band = w.band(p.dir)
                if not band[0] <= p.ut <= band[1]:
                    u2 = min(max(p.ut, band[0]), band[1])
                    if not any(e[4] is not p and abs(e[0] - p.s) < 2.5 and abs(e[1] - u2) < 0.5 for e in ents):
                        p.ut = u2                        # back to their own side
            step = 1.0 * dt
            p.u += max(-step, min(step, p.ut - p.u))

    def step(self, t, dt, cars):
        rng = self.rng
        for (wid, end), ta in list(self.arrive.items()):
            if t >= ta:
                w = self.walks[wid]
                self.peds.append(self.new_ped(w, (w.a - 0.5) if end == "a" else (w.b + 0.5), 1 if end == "a" else -1, t))
                dens = w.road.traffic_road.people / 100.0
                self.arrive[(wid, end)] = t + max(0.8, rng.expovariate(dens * 1.3 / 2.0))
        for (wl, end), ta in list(self.line_arrive.items()):
            if t >= ta:
                s0, d0 = (-0.5, 1) if end == "a" else (wl.line.length + 0.5, -1)
                self.peds.append(self.new_ped(wl, s0, d0, t))
                dens = wl.wp.people / 100.0
                self.line_arrive[(wl, end)] = t + max(0.8, rng.expovariate(dens * 1.3 / 2.0))
        on_walk, waiting = {}, {}
        for p in self.peds:
            if p.path is None:
                on_walk.setdefault(p.walk.id, []).append(p)
            elif p.key is not None and not p.on_road and p.slot is not None:
                waiting.setdefault(p.walk.id, []).append(p.slot[2])
        for wid, lst in on_walk.items():
            self.give_way(lst, waiting.get(wid, ()), dt)
        for p in self.peds:
            if p.path is None and isinstance(p.walk, WalkLine):
                self.step_line(p, t, dt)
                continue
            if p.path is None:
                w = p.walk
                s_old = p.s
                p.s += p.dir * p.v * dt
                p.walked += p.v * dt
                for s_c, key, ref, arm in w.crossings:
                    if (s_old - s_c) * (p.s - s_c) <= 0.0 and s_old != s_c:
                        share = w.road.traffic_road.cross
                        if rng.random() < share:
                            p.s = s_old
                            self.start_crossing(p, s_c, key, ref, arm, t)
                            break
                if p.path is not None:
                    continue
                if w.cyclic:
                    L = w.line.length
                    p.s %= L
                elif p.s < w.a or p.s > w.b:
                    end = w.end_a if p.s < w.a else w.end_b
                    if end is None:
                        if p.s < w.a - 1.0 or p.s > w.b + 1.0:
                            p.gone = True
                        continue
                    J, arm = end
                    p.s = min(max(p.s, w.a), w.b)
                    armside = "L" if w.side == arm["side"] else "R"
                    self.start_corner(p, J, arm, armside)
                continue
            # on a path (crossing or corner)
            if p.wait is not None and p.ps >= p.acc[p.wait] - 0.02 and p.key is not None and not p.on_road:
                if not self.may_cross(p, t, cars):
                    if not p.standing:
                        p.standing, p.t_stand = True, t
                    continue
                p.standing = False
                p.on_road = True
                key = p.key[0]
                self.want[key] = max(0, self.want.get(key, 0) - 1)
                self.on_zebra[key] = self.on_zebra.get(key, 0) + 1
                if p.slot is not None:
                    self.queue.get(p.slot[0], set()).discard(p.slot[1])
                    p.slot = None
            v = 1.3 if p.key is not None else p.v             # everyone crosses at the same pace
            k = 1.0
            if p.wait is not None and not p.on_road and p.key is not None:
                rest = p.acc[p.wait] - p.ps
                if 0.0 < rest < APPROACH:
                    ty = self.types[p.typ]
                    goal = _stop_goal(p.walked, rest, ty["prog"][-1], ty["together"])
                    k = min(1.3, max(0.7, (goal - p.walked) / rest))
                    p.goal = True
            p.ps += v * dt
            p.walked += v * dt * k
            if p.goal and p.wait is not None and p.ps >= p.acc[p.wait] - 0.02:
                ty = self.types[p.typ]                       # arrived: in step to stand from here
                p.walked, p.goal = _stop_goal(p.walked, 0.0, ty["prog"][-1], ty["together"]), None
            if p.on_road and p.wait is not None and p.ps >= p.acc[p.wait + 3]:
                p.on_road = False
                p.wait = None                            # across: no more waiting on this path
                key = p.key[0]
                self.on_zebra[key] = max(0, self.on_zebra.get(key, 0) - 1)
                p.standing = False
            if p.ps >= p.acc[-1]:
                _, w2, s2, d2, u2 = p.then
                p.walk, p.s, p.dir, p.u = w2, s2, d2, u2
                if p.key is not None:
                    p.ut = u2
                p.path, p.key, p.wait, p.face = None, None, None, None
        gone = [p for p in self.peds if p.gone]
        for p in gone:
            self.peds.remove(p)
            self.done.append(p)

    def step_line(self, p, t, dt):
        """Someone on a walk line: on to the next crossing (and its waiting grid), or on to the
        line that joins at the end."""
        wl = p.walk
        s_old = p.s
        p.s += p.dir * p.v * dt
        p.walked += p.v * dt
        for cx in wl.crossings:
            entry = cx["in"] if p.dir > 0 else cx["out"]
            if 0.0 < (entry - s_old) * p.dir <= 4.0 + p.v * dt and p.key is None:
                p.s = s_old
                self.start_line_crossing(p, cx, t)
                return
        if wl.cyclic:
            p.s %= wl.line.length
            return
        if 0.0 <= p.s <= wl.line.length:
            return
        end = "a" if p.s < 0.0 else "b"
        links = wl.links[end]
        if not links:
            if p.s < -1.0 or p.s > wl.line.length + 1.0:
                p.gone = True
            return
        ahead = [k for k in links if not (k[0] is wl)]
        o, s2, d2 = self.rng.choice(ahead or links)
        if o.wp.direction == "FORWARD":
            d2 = 1
        elif o.wp.direction == "BACKWARD":
            d2 = -1
        u2 = min(max(p.u, o.u_range()[0]), o.u_range()[1])
        p0 = wl.point(min(max(p.s, 0.0), wl.line.length), p.u)
        p1 = o.point(s2 + d2 * 0.8, u2)
        p.path, p.acc = _path([p0, p1])
        p.ps, p.wait, p.key = 0.0, None, None
        p.then = ("walk", o, s2 + d2 * 0.8, d2, u2)
        p.ut = keep_right(o, d2, self.rng)

    def start_line_crossing(self, p, cx, t):
        """Walk up to the crossing's waiting grid (rows across the line's width, then behind), wait if
        need be, then cross straight over."""
        wl = p.walk
        d = p.dir
        entry = cx["in"] if d > 0 else cx["out"]
        leave = cx["out"] if d > 0 else cx["in"]
        sp = cx["light"].traffic_light.spacing if cx["light"] is not None else 0.8
        lo, hi = wl.u_range()
        ncol = max(1, int((hi - lo) / sp) + 1)
        cols = [lo + (hi - lo) * (i + 0.5) / ncol for i in range(ncol)] if ncol > 1 else [(lo + hi) / 2]
        cols.sort(key=lambda u: u * d)               # the walker's right first
        side = (cx["key"], d)
        taken = self.queue.setdefault(side, set())
        idx = next(i for i in range(256) if i not in taken)
        taken.add(idx)
        row, j = divmod(idx, len(cols))
        u = cols[j]
        s_slot = entry - d * (0.4 + row * sp)
        p.slot = (side, idx, (s_slot, u))
        cur = wl.point(p.s, p.u)
        pts = [cur, wl.point(s_slot, u), wl.point(entry, u), wl.point(leave, u), wl.point(leave + d * 0.6, u),
               wl.point(leave + d * 1.6, u)]
        p.path, p.acc = _path(pts)
        p.ps, p.wait = 0.0, 1
        p.key = (cx["key"], cx["junction"][0], cx["junction"][1]) if cx["junction"] else (cx["key"], cx, None)
        p.then = ("walk", wl, leave + d * 1.6, d, u)
        _, tt, _ = wl.line.at(entry)
        p.face = tt * d
        self.want[cx["key"]] = self.want.get(cx["key"], 0) + 1

    def record(self, frame, t):
        for p in self.peds:
            ty = self.types[p.typ]
            if p.path is None:
                pos = p.walk.point(p.s, p.u)
                _, tt, _ = p.walk.line.at(p.s)
                head = tt * p.dir
            else:
                pos, head = _along(p.path, p.acc, p.ps)
            if p.standing:
                if p.face is not None:
                    head = p.face
                if ty["idle"] is not None and ty["idle_n"] > 1:
                    k = int((t - p.t_stand) * self.fps / ty["idle_step"])
                    per = 2 * (ty["idle_n"] - 1)
                    k %= per
                    fi = k if k < ty["idle_n"] else per - k
                else:
                    fi = 0
                mode = 1
            else:
                prog = ty["prog"]
                x = p.walked % prog[-1]
                fi = min(ty["n"] - 1, max(0, bisect.bisect_right(prog, x) - 1))
                mode = 0
            yaw = math.atan2(head.y, head.x) - math.pi / 2
            state = 0 if p.path is None else (1 if p.key is not None else 2)
            p.frames.append((frame, pos.x, pos.y, pos.z, yaw, mode, fi, state))


# ---------------------------------------------------------------- drawn lines: walk lines and traffic lights

class TrafficWalk(bpy.types.PropertyGroup):
    enabled: BoolProperty(default=False)
    width: FloatProperty(name="Width", default=2.4, min=0.6, max=12.0, unit='LENGTH', update=_upd,
                         description="How wide the stream of people is")
    people: FloatProperty(name="People", default=8.0, min=0.0, soft_max=60.0, update=_upd,
                          description="People on the line, per 100 m")
    direction: EnumProperty(name="Direction", items=(("BOTH", "Both Ways", ""), ("FORWARD", "Forward", "The way the curve is drawn"),
                                                     ("BACKWARD", "Backward", "Against the way the curve is drawn")),
                            update=_upd)


class TrafficLight(bpy.types.PropertyGroup):
    enabled: BoolProperty(default=False)
    cycle: FloatProperty(name="Cycle", default=40.0, min=15.0, soft_max=180.0, unit='TIME_ABSOLUTE', update=_upd,
                         description="Seconds for the whole cycle")
    walk: FloatProperty(name="Walk", default=10.0, min=3.0, soft_max=60.0, unit='TIME_ABSOLUTE', update=_upd,
                        description="Seconds of green for the people (cars have red then, and a little longer)")
    offset: FloatProperty(name="Offset", default=0.0, unit='TIME_ABSOLUTE', update=_upd)
    spacing: FloatProperty(name="Spacing", default=0.8, min=0.5, max=2.0, unit='LENGTH', update=_upd,
                           description="Space between people waiting (the waiting grid)")
    reach: FloatProperty(name="Reach", default=15.0, min=2.0, max=60.0, unit='LENGTH', update=_upd,
                         description="Crossings of its walk line this near are controlled by this light")
    poles: BoolProperty(name="Poles", default=True, update=_upd, description="Show signal poles for cars and people")


def light_state(lp, t):
    """A light at time t: (cars, walkers). Walk first, cars wait a little longer, then drive."""
    cyc = max(lp.cycle, lp.walk + PED_CLEAR + AMBER + ALL_RED + 4.0)
    x = (t + lp.offset) % cyc
    walk = "G" if x < lp.walk else "R"
    if x < lp.walk + PED_CLEAR:
        car = "R"
    elif x < cyc - AMBER - ALL_RED:
        car = "G"
    elif x < cyc - ALL_RED:
        car = "A"
    else:
        car = "R"
    return car, walk


class WalkLine:
    """A walk line drawn by the user: people walk along it, u metres left of it (u < 0: right)."""

    def __init__(self, ob, line):
        wp = ob.traffic_walk
        self.ob, self.line, self.wp = ob, line, wp
        self.width = wp.width
        self.a, self.b = 0.0, line.length
        self.cyclic = line.cyclic
        self.crossings, self.links = [], {"a": [], "b": []}
        self.id = ("line", ob.name)
        self.road = None

    def point(self, s, u):
        p, t, n = self.line.at(s)
        return p + n * u

    def u_range(self):
        h = max(0.05, self.width / 2 - 0.3)
        return -h, h

    def band(self, d):
        lo, hi = self.u_range()
        if hi - lo < 0.9:
            return lo, hi
        return (lo, -0.1) if d > 0 else (0.1, hi)

    def right_sign(self, d):
        return -float(d)


def _seg_hits(la, lb):
    """Where two centre lines cross: [(s on la, s on lb, sin of the angle)]."""
    out = []
    for i in range(len(la.P) - 1):
        a0, a1 = la.P[i], la.P[i + 1]
        lo_x, hi_x = min(a0.x, a1.x), max(a0.x, a1.x)
        lo_y, hi_y = min(a0.y, a1.y), max(a0.y, a1.y)
        for j in range(len(lb.P) - 1):
            b0, b1 = lb.P[j], lb.P[j + 1]
            if max(b0.x, b1.x) < lo_x or min(b0.x, b1.x) > hi_x or max(b0.y, b1.y) < lo_y or min(b0.y, b1.y) > hi_y:
                continue
            da, db = a1 - a0, b1 - b0
            den = da.x * db.y - da.y * db.x
            if abs(den) < 1e-9:
                continue
            w = b0 - a0
            fa = (w.x * db.y - w.y * db.x) / den
            fb = (w.x * da.y - w.y * da.x) / den
            if 0.0 <= fa <= 1.0 and 0.0 <= fb <= 1.0:
                sa = la.S[i] + (la.S[i + 1] - la.S[i]) * fa
                sb = lb.S[j] + (lb.S[j + 1] - lb.S[j]) * fb
                if any(abs(sa - o[0]) < 1.0 and abs(sb - o[1]) < 1.0 for o in out):
                    continue                             # the same crossing, at a sample boundary
                sin = abs(den) / max(1e-9, da.length * db.length)
                out.append((sa, sb, sin))
    return out


def _lights(scene):
    return [o for o in scene.objects if o.type == 'EMPTY' and o.traffic_light.enabled]


def make_walklines(scene, roads, cuts):
    """The walk lines of the scene, where they cross car lines (with the light that controls each
    crossing, or none: a zebra), and how their ends join other walk lines."""
    lines = []
    for ob in scene.objects:
        if ob.type == 'CURVE' and ob.traffic_walk.enabled:
            try:
                lines.append(WalkLine(ob, Line(ob)))
            except Exception as e:
                print("traffic:", e)
    lights = [(o, o.matrix_world.translation.copy()) for o in _lights(scene)]
    crossings = []
    for wl in lines:
        for curve, line in roads:
            r = curve.traffic_road
            for s_w, s_r, sin in _seg_hits(wl.line, line):
                if any(lo + 0.5 <= s_r <= hi - 0.5 for lo, hi, J in cuts.get(curve.name, ())):
                    continue                             # inside a junction: not here
                # on a junction's own zebra: the junction's lights decide
                jx = None
                for lo, hi, J in cuts.get(curve.name, ()):
                    if not J.jp.signals or J.jp.walk <= 0:
                        continue
                    for edge, sg in ((lo, -1), (hi, 1)):
                        if -1.0 <= (s_r - edge) * sg <= ZEBRA + 1.5:
                            jx = (J, arm_at(J, curve, edge))
                sin = max(0.35, sin)
                half_w = half_width(r) / sin + 0.4       # the road part, along the walk line
                zh = wl.width / 2 / sin + 0.3            # the zebra, along the road
                p, _, _ = wl.line.at(s_w)
                cx = {"walk": wl, "road": curve, "line": line, "s_walk": s_w, "s_road": s_r, "in": s_w - half_w,
                      "out": s_w + half_w, "zh": zh, "light": None, "point": p,
                      "key": ("w", wl.ob.name, len(wl.crossings)), "junction": None}
                if jx is not None and jx[1] is not None:
                    J, arm = jx
                    cx["junction"] = jx
                    cx["key"] = ("j", id(J), arm["index"])
                    wl.crossings.append(cx)
                    crossings.append(cx)
                    continue
                best = None
                for lo, lp in lights:
                    d = (lp - p).length
                    if d < lo.traffic_light.reach and (best is None or d < best[0]):
                        best = (d, lo)
                if best is not None:
                    cx["light"] = best[1]
                wl.crossings.append(cx)
                crossings.append(cx)
    # ends join other lines they touch
    for wl in lines:
        if wl.cyclic:
            continue
        for end, s_end in (("a", 0.0), ("b", wl.line.length)):
            p, _, _ = wl.line.at(s_end)
            for o in lines:
                if o is wl:
                    continue
                s, d = o.line.nearest(p)
                if d > 1.5:
                    continue
                dirs = []
                if s > 0.5 or o.cyclic:
                    dirs.append(-1)
                if s < o.line.length - 0.5 or o.cyclic:
                    dirs.append(1)
                for dd in dirs:
                    wl.links[end].append((o, s, dd))
    return lines, crossings


def walk_stops(crossings, tracks):
    """Cars stop before the walk-line crossings of their road: for the light, or for people (zebra)."""
    for cx in crossings:
        if cx["junction"] is not None:
            continue                                     # the junction's own stop lines and lights
        s_r, zh = cx["s_road"], cx["zh"]
        for t in tracks:
            if t.kind != "lane" or t.road is not cx["road"] or not (t.a + 0.5 < s_r < t.b - 0.5):
                continue
            ss = (s_r - zh - STOP_BACK - 0.6 - t.a) if t.d > 0 else (t.b - (s_r + zh + STOP_BACK + 0.6))
            if cx["light"] is not None:
                lp = cx["light"].traffic_light
                t.stops.append((ss, "signal", ((lambda tt, lp=lp: light_state(lp, tt)[0]), cx["key"])))
            else:
                t.stops.append((ss + STOP_BACK - 0.5, "zebra", cx["key"]))


def build_lights(scene, crossings):
    """Poles for each traffic light: a car signal at each stop line, a walk signal at each waiting place."""
    keep = set()
    Z = Vector((0, 0, 1))
    by_light = {}
    for cx in crossings:
        if cx["light"] is not None:
            by_light.setdefault(cx["light"], []).append(cx)
    for lo, cxs in by_light.items():
        lp = lo.traffic_light
        if not lp.poles:
            continue
        bm = bmesh.new()
        for cx in cxs:
            r = cx["road"].traffic_road
            line, s_r, zh = cx["line"], cx["s_road"], cx["zh"]
            half = half_width(r)
            for d in ((1,) if r.one_way else (1, -1)):
                sl = s_r - zh - STOP_BACK - 0.4 if d > 0 else s_r + zh + STOP_BACK + 0.4
                p, t, n = line.at(sl)
                fwd = t * d
                right = -n * d if r.drive == 'RIGHT' else n * d
                _signal_head(bm, p + right * (half + 0.45) + Z * (r.kerb if r.pavement > 0 else 0.0), -fwd,
                             -right, with_walk=False)
            wl = cx["walk"]
            for d, s_at in ((1, cx["in"] - 0.4), (-1, cx["out"] + 0.4)):
                p, t, n = wl.line.at(s_at)
                across = t * d
                side = Vector((across.y, -across.x, 0.0))          # the walker's right
                base = p + side * (wl.width / 2 + 0.25)
                _box(bm, base + Z * 1.3, (across, across.cross(Z), Z), (0.09, 0.09, 2.6), 0)
                ph = base + Z * 2.3 + across * 0.12
                _box(bm, ph, (across, across.cross(Z), Z), (0.16, 0.26, 0.5), 1)
                for i, mat in enumerate((5, 6)):      # seen by the people waiting across the road
                    _quad(bm, ph + across * 0.082 + Z * (0.11 - 0.22 * i), across.cross(Z), Z, 0.18, 0.18, mat)
        tag = lo.name
        _signal_object(tag, "Signals", bm, lambda tt, lp=lp: light_state(lp, tt), scene)
        keep.add((tag, "Signals"))
    return keep


_PED_GROUP = "Traffic Person"


def ped_group():
    ng = bpy.data.node_groups.get(_PED_GROUP)
    if ng is not None:
        return ng
    ng = bpy.data.node_groups.new(_PED_GROUP, 'GeometryNodeTree')
    ng.interface.new_socket("Geometry", in_out='INPUT', socket_type='NodeSocketGeometry')
    ng.interface.new_socket("Geometry", in_out='OUTPUT', socket_type='NodeSocketGeometry')
    ng.interface.new_socket("Walk", in_out='INPUT', socket_type='NodeSocketCollection')
    ng.interface.new_socket("Stand", in_out='INPUT', socket_type='NodeSocketCollection')
    ng.interface.new_socket("Standing", in_out='INPUT', socket_type='NodeSocketInt')
    ng.interface.new_socket("Frame", in_out='INPUT', socket_type='NodeSocketInt')
    nd, ln = ng.nodes, ng.links
    gi = nd.new('NodeGroupInput'); go = nd.new('NodeGroupOutput')
    pts = nd.new('GeometryNodePoints')
    pts.inputs['Count'].default_value = 1
    joins = []
    for name, want in (("Walk", 0), ("Stand", 1)):
        ci = nd.new('GeometryNodeCollectionInfo')
        ci.inputs['Separate Children'].default_value = True
        ci.inputs['Reset Children'].default_value = True
        ln.new(gi.outputs[name], ci.inputs['Collection'])
        cmp = nd.new('FunctionNodeCompare'); cmp.data_type = 'INT'; cmp.operation = 'EQUAL'
        ln.new(gi.outputs['Standing'], cmp.inputs['A']); cmp.inputs['B'].default_value = want
        iop = nd.new('GeometryNodeInstanceOnPoints')
        ln.new(pts.outputs[0], iop.inputs['Points'])
        ln.new(cmp.outputs[0], iop.inputs['Selection'])
        ln.new(ci.outputs[0], iop.inputs['Instance'])
        iop.inputs['Pick Instance'].default_value = True
        ln.new(gi.outputs['Frame'], iop.inputs['Instance Index'])
        joins.append(iop.outputs[0])
    join = nd.new('GeometryNodeJoinGeometry')
    for j in joins:
        ln.new(j, join.inputs[0])
    ln.new(join.outputs[0], go.inputs[0])
    return ng


def _set_input(md, ident, value):
    """Set a geometry nodes modifier input (newer Blender keeps them under .properties.inputs)."""
    props = getattr(md, "properties", None)
    if props is not None and hasattr(props, "inputs"):
        getattr(props.inputs, ident).value = value
    else:
        md[ident] = value


def _input_path(mod_name, ident):
    probe = bpy.types.NodesModifier.bl_rna.properties.get("properties")
    if probe is not None:
        return 'modifiers["%s"].properties.inputs.%s.value' % (mod_name, ident)
    return 'modifiers["%s"]["%s"]' % (mod_name, ident)


def build_peds(scene, peds, types):
    col = bpy.data.collections.get("Traffic People")
    if col is None:
        col = bpy.data.collections.new("Traffic People")
        _root().children.link(col)
    for o in list(col.objects):
        act = o.animation_data.action if o.animation_data else None
        me = o.data
        bpy.data.objects.remove(o)
        if act is not None and act.users == 0:
            bpy.data.actions.remove(act)
        if me is not None and me.users == 0:
            bpy.data.meshes.remove(me)
    if not peds:
        col["traffic_people"] = 0
        return col
    ng = ped_group()
    ids = {s.name: s.identifier for s in ng.interface.items_tree if s.item_type == 'SOCKET' and s.in_out == 'INPUT'}
    for p in peds:
        ty = types[p.typ]
        me = bpy.data.meshes.new("person")
        ob = bpy.data.objects.new("person %03d" % p.id, me)
        col.objects.link(ob)
        ob["traffic_kind"] = "Person"
        md = ob.modifiers.new("Person", 'NODES')
        md.node_group = ng
        _set_input(md, ids["Walk"], ty["walk"])
        _set_input(md, ids["Stand"], ty["idle"] if ty["idle"] is not None else ty["walk"])
        fr = p.frames
        ob.location = fr[0][1:4]
        ob.rotation_euler = (0, 0, fr[0][4])
        ch = _native_keys(fr, (5, 6), scene)
        if ch is not None:
            x, y, z, yaw, standing, frame, vis = ch
            _keys_flat(ob, [("location", 0, x, False), ("location", 1, y, False), ("location", 2, z, False),
                            ("rotation_euler", 2, yaw, False),
                            (_input_path("Person", ids["Standing"]), 0, standing, True),
                            (_input_path("Person", ids["Frame"]), 0, frame, True),
                            ("hide_render", 0, vis, True), ("hide_viewport", 0, vis, True)])
            continue
        yaws, prev = [], None
        for f in fr:
            y = f[4]
            if prev is not None:
                while y - prev > math.pi:
                    y -= 2 * math.pi
                while y - prev < -math.pi:
                    y += 2 * math.pi
            yaws.append(y); prev = y
        _keys(ob, {("location", 0): [(f[0], f[1]) for f in fr], ("location", 1): [(f[0], f[2]) for f in fr],
                   ("location", 2): [(f[0], f[3]) for f in fr],
                   ("rotation_euler", 2): [(f[0], y) for f, y in zip(fr, yaws)]})
        steps = {}
        for i, name in ((5, "Standing"), (6, "Frame")):
            kv, pv = [], None
            for f in fr:
                if f[i] != pv:
                    kv.append((float(f[0]), float(f[i]))); pv = f[i]
            steps[(_input_path("Person", ids[name]), 0)] = kv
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
    col["traffic_people"] = len(peds)
    return col


def build_cars(scene, tracks, juncs, seed, lights, walks=None, ends=None, lines=()):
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
    types = ped_types() if (walks or lines) else []
    fps = scene.render.fps / scene.render.fps_base
    pedsim = PedSim(scene, None, juncs, walks or [], ends or {}, types, random.Random(seed * 31 + 5), fps,
                    lines) if types else None
    import time
    t0 = time.time()
    cars = simulate(scene, tracks, juncs, rng, pedsim)
    t1 = time.time()
    peds = [p for p in (pedsim.done + pedsim.peds) if p.frames] if pedsim else []
    build_peds(scene, peds, types)
    t2 = time.time()
    LAST["timing"] = {"simulate": round(t1 - t0, 2), "people objects": round(t2 - t1, 2)}
    LAST["peds"] = peds
    LAST["walks"] = walks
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
        ch = _native_keys(fr, (5, 6, 7), scene)
        if ch is not None:
            x, y, z, yaw, brake, ind_l, ind_r, vis = ch
            _keys_flat(ob, [("location", 0, x, False), ("location", 1, y, False), ("location", 2, z, False),
                            ("rotation_euler", 2, yaw, False), ('["brake"]', 0, brake, True),
                            ('["ind_l"]', 0, ind_l, True), ('["ind_r"]', 0, ind_r, True),
                            ("hide_render", 0, vis, True), ("hide_viewport", 0, vis, True)])
            continue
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
    LAST.setdefault("timing", {})["car objects"] = round(time.time() - t2, 2)
    LAST["cars"] = cars
    LAST["tracks"] = tracks
    return col, cars


def auto_junctions(scene):
    """A junction wherever two car lines cross, or one ends on another (unless one is there)."""
    roads = []
    for c in _roads(scene):
        try:
            roads.append((c, Line(c)))
        except Exception:
            pass
    have = [o.matrix_world.translation.copy() for o in _junction_objects(scene)]
    for i, (ca, la) in enumerate(roads):
        for cb, lb in roads[i + 1:]:
            pts = [la.at(sa)[0] for sa, sb, sin in _seg_hits(la, lb)]
            for l1, l2 in ((la, lb), (lb, la)):
                if l1.cyclic:
                    continue
                for s_end in (0.0, l1.length):
                    p = l1.at(s_end)[0]
                    s2, d = l2.nearest(p)
                    if d < 3.0:
                        pts.append(l2.at(s2)[0])
            for p in pts:
                if any((p.xy - h.xy).length < 6.0 for h in have):
                    continue
                ob = bpy.data.objects.new("Junction", None)
                ob.empty_display_type = 'CIRCLE'
                ob.empty_display_size = 3.0
                ob.rotation_euler.x = math.pi / 2
                _root().objects.link(ob)
                ob.location = p
                ob.traffic_junction.enabled = True
                ob["traffic_auto"] = True
                have.append(p.copy())


def rebuild_all(scene=None):
    """Build every road, junction, light and car of the scene again."""
    global _BUSY
    if _BUSY:
        return None
    scene = scene or bpy.context.scene
    _BUSY = True
    try:
        if scene.traffic_auto_junctions:
            auto_junctions(scene)
        roads, juncs, cuts = layout(scene)
        lines, wcross = make_walklines(scene, roads, cuts)
        keep = set()
        for curve, line in roads:
            extra = [(cx["s_road"], cx["zh"], cx["light"] is not None) for cx in wcross
                     if cx["road"] is curve and cx["junction"] is None]
            build_road(curve, line, pieces_of(line, cuts[curve.name]), juncs, extra)
            curve["traffic_length"] = line.length
            keep.add((curve.name, "Road"))
        for J in juncs:
            build_junction(J)
            keep.add((J.ob.name, "Junction"))
        keep |= build_signals(scene, roads, juncs)
        keep |= build_lights(scene, wcross)
        _clear_owned(keep)
        tracks = make_tracks(roads, juncs, cuts)
        walk_stops(wcross, tracks)
        walks, ends = make_walks(roads, juncs, cuts)
        seed = sum(c.traffic_road.seed for c, _ in roads)
        lights = any(c.traffic_road.lights for c, _ in roads)
        build_cars(scene, tracks, juncs, seed, lights, walks, ends, lines)
        LAST["juncs"] = juncs
        LAST["lines"], LAST["wcross"] = lines, wcross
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


def add_people(context, count=6, report=None):
    """Bake walkers (and a waiting motion) for a few people from the people folders, for the streets."""
    import viz_people_browser as B
    import viz_people_paths as PP
    import viz_people_places as PL
    import viz_people_retarget as RT
    motions = RT.find_motions()
    have = {w.get("people_person") for w in PP.walker_types()}
    people = [e for e in B.people() if e["kind"] == "rigged" and e["format"] != "max" and e["key"] not in have]
    rnd = random.Random(len(have) + 7)
    rnd.shuffle(people)
    made = 0
    for e in people:
        if made >= count:
            break
        woman = PP.is_woman(e["key"])
        walk = PP.default_walk(e, motions)
        if walk is None:
            continue
        try:
            PP.make_walker(context, e, walk)
        except Exception as ex:
            if report:
                report("%s: %s" % (e["key"], ex))
            continue
        waits = PL.motions_for("STAND", motions, woman)
        waits.sort(key=lambda m: ("wait" not in m["name"].lower(), m["name"]))
        if waits:
            try:
                PL.make_actor(context, e, waits[0], "STAND", frames=60, step=2)
            except Exception as ex:
                if report:
                    report("%s, %s: %s" % (e["key"], waits[0]["name"], ex))
        made += 1
    return made


class TRAFFIC_OT_add_people(bpy.types.Operator):
    """Bake a few people from your people folders to walk the pavements and cross the streets"""
    bl_idname = "traffic.add_people"
    bl_label = "Add People"
    bl_options = {'REGISTER', 'UNDO'}
    count: IntProperty(name="People", default=6, min=1, max=40)

    def execute(self, context):
        msgs = []
        n = add_people(context, self.count, msgs.append)
        for m in msgs[:5]:
            self.report({'WARNING'}, m)
        if n == 0 and not ped_types():
            self.report({'ERROR'}, "No rigged people found in the people folders")
            return {'CANCELLED'}
        rebuild_all(context.scene)
        self.report({'INFO'}, "%d people added" % n)
        return {'FINISHED'}


class TRAFFIC_OT_car_line(bpy.types.Operator):
    """Make the selected curves car lines: cars drive along them the way they are drawn (set the lanes
    each way), with or without a road surface; where car lines cross, a junction is made"""
    bl_idname = "traffic.car_line"
    bl_label = "Car Line"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return any(o.type == 'CURVE' for o in context.selected_objects)

    def execute(self, context):
        global _BUSY
        _BUSY = True
        try:
            for ob in context.selected_objects:
                if ob.type == 'CURVE' and not ob.traffic_walk.enabled:
                    r = ob.traffic_road
                    r.enabled = True
                    r.pavement = 0.0
                    r.people = 0.0
        finally:
            _BUSY = False
        rebuild_all(context.scene)
        return {'FINISHED'}


class TRAFFIC_OT_walk_line(bpy.types.Operator):
    """Make the selected curves walk lines: people walk along them; where one crosses a car line,
    cars give way (or a traffic light on it decides)"""
    bl_idname = "traffic.walk_line"
    bl_label = "Walk Line"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return any(o.type == 'CURVE' for o in context.selected_objects)

    def execute(self, context):
        global _BUSY
        _BUSY = True
        try:
            for ob in context.selected_objects:
                if ob.type == 'CURVE' and not ob.traffic_road.enabled:
                    ob.traffic_walk.enabled = True
        finally:
            _BUSY = False
        rebuild_all(context.scene)
        return {'FINISHED'}


class TRAFFIC_OT_remove_line(bpy.types.Operator):
    """This curve is no longer a walk line"""
    bl_idname = "traffic.remove_line"
    bl_label = "Remove Walk Line"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        ob = context.active_object
        if ob is not None and ob.type == 'CURVE':
            ob.traffic_walk.enabled = False
        rebuild_all(context.scene)
        return {'FINISHED'}


def add_light(context, at):
    """A traffic light on the walk line nearest to at, where it crosses a car line if one is near."""
    scene = context.scene
    roads = []
    for c in _roads(scene):
        try:
            roads.append((c, Line(c)))
        except Exception:
            pass
    cands = []                                     # (distance, point, at a crossing)
    for ob in scene.objects:
        if ob.type != 'CURVE' or not ob.traffic_walk.enabled:
            continue
        wl = Line(ob)
        s, d = wl.nearest(at)
        cands.append((d, wl.at(s)[0], False))
        for c, line in roads:                      # snap to a crossing when there is one near
            for s_w, s_r, sin in _seg_hits(wl, line):
                q = wl.at(s_w)[0]
                cands.append(((q - at).length, q, True))
    near_x = [c for c in cands if c[2] and c[0] < 15.0]
    best = min(near_x or cands, key=lambda c: c[0], default=None)
    if best is None:
        return None
    global _BUSY
    ob = bpy.data.objects.new("Traffic Light", None)
    ob.empty_display_type = 'CUBE'
    ob.empty_display_size = 0.6
    _root().objects.link(ob)
    ob.location = best[1] + Vector((0, 0, 0.6))
    _BUSY = True
    ob.traffic_light.enabled = True
    _BUSY = False
    rebuild_all(scene)
    return ob


def _line_curve(name, pts, at):
    cd = bpy.data.curves.new(name, 'CURVE')
    cd.dimensions = '3D'
    sp = cd.splines.new('POLY')
    sp.points.add(len(pts) - 1)
    for q, (x, y) in zip(sp.points, pts):
        q.co = (at.x + x, at.y + y, at.z, 1.0)
    ob = bpy.data.objects.new(name, cd)
    _root().objects.link(ob)
    return ob


def add_preset(context, kind, at):
    """A ready street at `at`: STREET (a road with walk lines on both sides, one crossing with a light
    and one zebra), CROSSROADS (two roads crossing, with lights) or TEE (one road ending on another)."""
    global _BUSY
    scene = context.scene
    made = []
    _BUSY = True
    try:
        if kind == 'STREET':
            car = _line_curve("Street", [(-100, 0), (100, 0)], at)
            car.traffic_road.enabled = True
            car.traffic_road.pavement = 0.0
            car.traffic_road.people = 0.0
            e = half_width(car.traffic_road) + 2.0
            made = [car]
            # two walks, each along one pavement and across the road to the other (at the light, at the zebra)
            for name, pts in (("Walk Light", [(-100, e), (-20, e), (-20, -e), (100, -e)]),
                              ("Walk Zebra", [(-100, -e - 1.5), (30, -e - 1.5), (30, e + 1.5), (100, e + 1.5)])):
                ob = _line_curve(name, pts, at)
                ob.traffic_walk.enabled = True
                made.append(ob)
        else:
            a = _line_curve("Road A", [(-100, 0), (100, 0)], at)
            b = _line_curve("Road B", [(0, -100), (0, 100 if kind == 'CROSSROADS' else 0)], at)
            for ob in (a, b):
                r = ob.traffic_road
                r.enabled = True
                r.pavement = 0.0
                r.people = 0.0
            made = [a, b]
    finally:
        _BUSY = False
    if kind == 'STREET':
        rebuild_all(scene)
        add_light(context, at + Vector((-20.0, 0.0, 0.0)))
        return made
    if not scene.traffic_auto_junctions:
        add_junction(context, at.copy())
    else:
        rebuild_all(scene)
    J = min(LAST.get("juncs") or (), key=lambda J: (J.at.to_2d() - at.to_2d()).length, default=None)
    d = (J.R if J is not None else 6.25) + 1.5             # on the junction's zebras
    lines = [("Walk N", [(-60, d), (60, d)]), ("Walk S", [(-60, -d), (60, -d)])]
    if kind == 'CROSSROADS':
        lines += [("Walk E", [(d, -60), (d, 60)]), ("Walk W", [(-d, -60), (-d, 60)])]
    else:
        lines += [("Walk E", [(d, -60), (d, d)]), ("Walk W", [(-d, -60), (-d, d)])]
    _BUSY = True
    try:
        for name, pts in lines:
            ob = _line_curve(name, pts, at)
            ob.traffic_walk.enabled = True
            made.append(ob)
    finally:
        _BUSY = False
    rebuild_all(scene)
    return made


class TRAFFIC_OT_add_preset(bpy.types.Operator):
    """Add a ready-made street at the 3D cursor, drawn as car lines and walk lines you can then edit"""
    bl_idname = "traffic.add_preset"
    bl_label = "Add Street Preset"
    bl_options = {'REGISTER', 'UNDO'}

    kind: EnumProperty(name="Preset", items=(
        ('STREET', "Street", "A road with walk lines on both sides, a crossing with lights and a zebra"),
        ('CROSSROADS', "Crossroads", "Two roads crossing, with traffic lights and zebras on every arm"),
        ('TEE', "T-Junction", "A road ending on another, with lights and zebras")))

    def execute(self, context):
        made = add_preset(context, self.kind, context.scene.cursor.location.copy())
        for o in context.selected_objects:
            o.select_set(False)
        for o in made:
            o.select_set(True)
        if made:
            context.view_layer.objects.active = made[0]
        return {'FINISHED'}


class TRAFFIC_OT_add_light(bpy.types.Operator):
    """Put a traffic light on a walk line where it crosses a car line, near the 3D cursor: people wait
    at it for the green man, cars stop when it is red for them"""
    bl_idname = "traffic.add_light"
    bl_label = "Add Traffic Light at Cursor"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        ob = add_light(context, context.scene.cursor.location.copy())
        if ob is None:
            self.report({'WARNING'}, "Draw a walk line first")
            return {'CANCELLED'}
        for o in context.selected_objects:
            o.select_set(False)
        ob.select_set(True)
        context.view_layer.objects.active = ob
        return {'FINISHED'}


class TRAFFIC_OT_remove_light(bpy.types.Operator):
    """Remove this traffic light (the crossing becomes a zebra)"""
    bl_idname = "traffic.remove_light"
    bl_label = "Remove Traffic Light"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        ob = context.active_object
        if ob is not None and ob.type == 'EMPTY' and ob.traffic_light.enabled:
            bpy.data.objects.remove(ob)
        rebuild_all(context.scene)
        return {'FINISHED'}


def _light_ob(context):
    ob = context.active_object
    if ob is not None and ob.type == 'EMPTY' and ob.traffic_light.enabled:
        return ob
    name = ob.get("traffic_owner") if ob else None
    o = bpy.data.objects.get(name) if name else None
    return o if o is not None and o.type == 'EMPTY' and o.traffic_light.enabled else None


class TRAFFIC_PT_road(bpy.types.Panel):
    bl_label = "Traffic"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "Traffic"

    def footer(self, context, lay):
        box = lay.box()
        try:
            import viz_people_paths as PP
            n_types = len(PP.walker_types())
        except Exception:
            n_types = 0
        row = box.row()
        row.label(text="%d people to pick from" % n_types, icon='COMMUNITY')
        row.operator("traffic.add_people", text="Add People", icon='ADD')
        cars = bpy.data.collections.get("Traffic Cars")
        peds = bpy.data.collections.get("Traffic People")
        box.label(text="%d cars, %d people in the scene" % (cars.get("traffic_cars", 0) if cars else 0,
                                                             peds.get("traffic_people", 0) if peds else 0))
        row = lay.row(align=True)
        row.operator("traffic.add_light", icon='LIGHT')
        row.operator("traffic.add_junction", text="Junction", icon='ADD')
        lay.prop(context.scene, "traffic_auto_junctions")
        lay.operator_menu_enum("traffic.add_preset", "kind", text="Add Preset", icon='PRESET')
        lay.operator("traffic.update", icon='FILE_REFRESH')

    def draw(self, context):
        lay = self.layout
        lo = _light_ob(context)
        if lo is not None:
            lp = lo.traffic_light
            lay.label(text="Traffic Light", icon='LIGHT')
            col = lay.column(align=True)
            col.prop(lp, "cycle"); col.prop(lp, "walk"); col.prop(lp, "offset")
            col = lay.column(align=True)
            col.prop(lp, "spacing"); col.prop(lp, "reach"); col.prop(lp, "poles")
            row = lay.row(align=True)
            row.operator("traffic.update", icon='FILE_REFRESH')
            row.operator("traffic.remove_light", icon='TRASH', text="")
            return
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
        ob = context.active_object
        curve = ob if ob is not None and ob.type == 'CURVE' else _road_curve(context)
        if curve is None:
            lay.label(text="Draw a curve, then make it a car line or a walk line")
            self.footer(context, lay)
            return
        if curve.traffic_walk.enabled:
            w = curve.traffic_walk
            lay.label(text="Walk Line", icon='MOD_DASH')
            col = lay.column(align=True)
            col.prop(w, "width"); col.prop(w, "people"); col.prop(w, "direction", text="")
            lay.operator("traffic.remove_line", icon='TRASH')
            self.footer(context, lay)
            return
        r = curve.traffic_road
        if not r.enabled:
            col = lay.column(align=True)
            col.operator("traffic.car_line", icon='AUTO')
            col.operator("traffic.walk_line", icon='MOD_DASH')
            col.separator()
            col.operator("traffic.new_road", text="Street with Pavements", icon='MESH_GRID')
            self.footer(context, lay)
            return
        lay.label(text="Car Line" if r.pavement <= 0 else "Street", icon='AUTO')
        col = lay.column(align=True)
        col.prop(r, "lanes"); col.prop(r, "one_way"); col.prop(r, "drive", expand=True)
        col = lay.column(align=True)
        col.prop(r, "surface")
        col.prop(r, "lane_width")
        if r.surface:
            col.prop(r, "pavement"); col.prop(r, "kerb")
        col = lay.column(align=True)
        col.prop(r, "speed"); col.prop(r, "flow"); col.prop(r, "lights"); col.prop(r, "seed")
        if r.pavement > 0:
            box = lay.box()
            box.label(text="People on the pavements")
            col = box.column(align=True)
            col.prop(r, "people"); col.prop(r, "cross")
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
        lay.label(text="%.0f m long" % curve.get("traffic_length", 0.0))
        lay.operator("traffic.remove_road", icon='TRASH')
        self.footer(context, lay)


CLASSES = (TrafficCrossing, TrafficRoad, TrafficJunction, TrafficWalk, TrafficLight, TRAFFIC_OT_new_road,
           TRAFFIC_OT_update, TRAFFIC_OT_remove_road, TRAFFIC_OT_add_crossing, TRAFFIC_OT_remove_crossing,
           TRAFFIC_OT_add_junction, TRAFFIC_OT_remove_junction, TRAFFIC_OT_add_people, TRAFFIC_OT_car_line,
           TRAFFIC_OT_walk_line, TRAFFIC_OT_remove_line, TRAFFIC_OT_add_light, TRAFFIC_OT_remove_light, TRAFFIC_OT_add_preset,
           TRAFFIC_PT_road)


def register():
    for c in CLASSES:
        bpy.utils.register_class(c)
    bpy.types.Object.traffic_road = PointerProperty(type=TrafficRoad)
    bpy.types.Object.traffic_junction = PointerProperty(type=TrafficJunction)
    bpy.types.Object.traffic_walk = PointerProperty(type=TrafficWalk)
    bpy.types.Object.traffic_light = PointerProperty(type=TrafficLight)
    bpy.types.Scene.traffic_auto_junctions = BoolProperty(
        name="Junctions Where Lines Cross", default=True, update=_upd,
        description="Make a junction wherever car lines cross or one ends on another")


def unregister():
    del bpy.types.Scene.traffic_auto_junctions
    del bpy.types.Object.traffic_light
    del bpy.types.Object.traffic_walk
    del bpy.types.Object.traffic_junction
    del bpy.types.Object.traffic_road
    for c in reversed(CLASSES):
        bpy.utils.unregister_class(c)
