"""BlenderViz traffic: roads, cars and traffic lights.

Draw a curve and press New Road: it becomes a street with lanes both ways, kerbs and pavements,
and fills with cars. Add a crossing and the street gets a zebra, stop lines and traffic lights;
the cars stop at red (brake lights on) and drive on at green. On streets with more than one
lane each way, cars overtake and move back, signalling first. Cars are simple boxes for now,
with headlights, rear lights, brake lights and indicators.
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
        best = min(range(len(self.P)), key=lambda i: (self.P[i].xy - p.xy).length_squared)
        return self.S[best]


# ---------------------------------------------------------------- settings

def _upd(self, context):
    ob = self.id_data
    if not _BUSY and ob.traffic_road.enabled:
        try:
            rebuild(ob)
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
                        description="Cars entering each lane a minute (a closed road: how full it is)")
    lights: BoolProperty(name="Headlights", default=True, update=_upd)
    seed: IntProperty(name="Seed", default=0, update=_upd)
    crossings: CollectionProperty(type=TrafficCrossing)


_BUSY = False
LAST = {}                       # road name -> the cars of its last build (for checks)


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
    """(cars, walkers) at time t: cars 'G', 'A' or 'R'; walkers 'G' or 'R'."""
    if not cr.signals:
        return "G", "R"
    cyc = cr.green + AMBER + ALL_RED + cr.walk + PED_CLEAR
    x = (t + cr.offset) % cyc
    car = "G" if x < cr.green else ("A" if x < cr.green + AMBER else "R")
    w0 = cr.green + AMBER + ALL_RED
    return car, ("G" if w0 <= x < w0 + cr.walk else "R")


def stop_s(line, cr, d):
    """Where a car's front stops for a crossing, in its own lane's distance."""
    if d > 0:
        return cr.s - ZEBRA / 2 - STOP_BACK - 0.6
    return line.length - (cr.s + ZEBRA / 2 + STOP_BACK + 0.6)


# ---------------------------------------------------------------- building

def _objects_of(curve, kind):
    return [o for o in bpy.data.objects if o.get("traffic_road") == curve.name and o.get("traffic_kind") == kind]


def _root():
    col = bpy.data.collections.get(ROOT)
    if col is None:
        col = bpy.data.collections.new(ROOT)
        bpy.context.scene.collection.children.link(col)
    return col


def _own_object(curve, kind, data, col=None):
    for o in _objects_of(curve, kind):
        old = o.data
        o.data = data
        if old is not None and old.users == 0:
            bpy.data.meshes.remove(old)
        return o
    o = bpy.data.objects.new("%s %s" % (curve.name, kind), data)
    (col or _root()).objects.link(o)
    o["traffic_road"] = curve.name
    o["traffic_kind"] = kind
    return o


def build_road(curve, line):
    r = curve.traffic_road
    half = half_width(r)
    pw, kb = r.pavement, r.kerb
    # cross-section: (offset to the left, height, material of the face up to the next point)
    prof = [(-half - pw, 0.0, 2), (-half - pw, kb, 1), (-half, kb, 2), (-half, 0.0, 0), (half, 0.0, 2), (half, kb, 1),
            (half + pw, kb, 2), (half + pw, 0.0, 0)]
    if pw <= 0.0:
        prof = [(-half, kb, 2), (-half, 0.0, 0), (half, 0.0, 2), (half, kb, 0)]
    bm = bmesh.new()
    rows = []
    for i, s in enumerate(line.S):
        p, t, n = line.P[i], line.T[i], line.N[i]
        rows.append([bm.verts.new(p + n * o + Vector((0, 0, z))) for o, z, _ in prof])
    m = len(rows)
    for i in range(m - 1):
        a, b = rows[i], rows[i + 1]
        for j in range(len(prof) - 1):
            f = bm.faces.new((a[j], b[j], b[j + 1], a[j + 1]))
            f.material_index = prof[j][2]
    # markings: strips just above the asphalt
    lift = Vector((0, 0, 0.004))

    def strip(s0, s1, o, w):
        s0, s1 = max(0.0, s0), min(line.length, s1)
        if s1 - s0 < 0.05:
            return
        k = max(1, int(math.ceil((s1 - s0) / STEP)))
        prev = None
        for i in range(k + 1):
            p, t, n = line.at(s0 + (s1 - s0) * i / k)
            row = (bm.verts.new(p + n * (o - w / 2) + lift), bm.verts.new(p + n * (o + w / 2) + lift))
            if prev is not None:
                f = bm.faces.new((prev[0], row[0], row[1], prev[1]))
                f.material_index = 3
            prev = row

    blocked = []                                     # stretches without lane lines: the crossings
    for cr in r.crossings:
        blocked.append((cr.s - ZEBRA / 2 - STOP_BACK - 0.4, cr.s + ZEBRA / 2 + STOP_BACK + 0.4))

    def free_pieces(s0, s1):
        cuts = sorted(blocked)
        out, cur = [], s0
        for a, b in cuts:
            if b <= cur or a >= s1:
                continue
            if a > cur:
                out.append((cur, a))
            cur = max(cur, b)
        if cur < s1:
            out.append((cur, s1))
        return out

    def dashed(o, w, on=3.0, off=6.0):
        for a, b in free_pieces(0.0, line.length):
            s = a
            while s < b:
                strip(s, min(b, s + on), o, w)
                s += on + off

    def solid(o, w):
        for a, b in free_pieces(0.0, line.length):
            strip(a, b, o, w)

    lanes = lanes_of(r)
    if not r.one_way:
        (solid if r.lanes > 1 else dashed)(0.0, 0.12)
    for d, k, o in lanes:
        if k < r.lanes - 1:
            nxt = [x for x in lanes if x[0] == d and x[1] == k + 1][0][2]
            dashed((o + nxt) / 2, 0.12)
    for cr in r.crossings:
        o = -half + 0.25
        while o + 0.5 <= half - 0.15:
            strip(cr.s - ZEBRA / 2, cr.s + ZEBRA / 2, o + 0.25, 0.5)
            o += 1.0
        for d in ((1,) if r.one_way else (1, -1)):
            offs = [x[2] for x in lanes if x[0] == d]
            lo, hi = min(offs) - r.lane_width / 2, max(offs) + r.lane_width / 2
            sl = cr.s - ZEBRA / 2 - STOP_BACK if d > 0 else cr.s + ZEBRA / 2 + STOP_BACK
            strip(sl - 0.15, sl + 0.15, (lo + hi) / 2, hi - lo)
    me = bpy.data.meshes.new(curve.name + " Road")
    bm.to_mesh(me)
    bm.free()
    for mt in road_materials():
        me.materials.append(mt)
    ob = _own_object(curve, "Road", me)
    return ob


def build_signals(curve, line):
    r = curve.traffic_road
    half = half_width(r)
    bm = bmesh.new()
    Z = Vector((0, 0, 1))
    any_ = False
    for cr in r.crossings:
        if not cr.signals:
            continue
        for d in ((1,) if r.one_way else (1, -1)):
            any_ = True
            # on the pavement at the drivers' kerb side, just before the stop line
            sl = cr.s - ZEBRA / 2 - STOP_BACK - 0.4 if d > 0 else cr.s + ZEBRA / 2 + STOP_BACK + 0.4
            p, t, n = line.at(sl)
            fwd = t * d                                  # the way the cars drive
            right = -n * d if r.drive == 'RIGHT' else n * d
            base = p + right * (half + 0.45) + Vector((0, 0, r.kerb))
            _box(bm, base + Z * 1.6, (fwd, fwd.cross(Z), Z), (0.1, 0.1, 3.2), 0)
            face = -fwd                                  # the head looks at the cars coming
            side = face.cross(Z)
            head = base + Z * 2.75 + face * 0.18
            _box(bm, head, (face, side, Z), (0.22, 0.32, 0.92), 1)
            for i, mat in enumerate((2, 3, 4)):
                _quad(bm, head + face * 0.112 + Z * (0.28 - 0.28 * i), side, Z, 0.2, 0.2, mat)
            # the walkers' signal: on the same pole, looking across the road
            across = -right
            ph = base + Z * 2.15 + across * 0.14
            _box(bm, ph, (across, across.cross(Z), Z), (0.16, 0.26, 0.5), 1)
            for i, mat in enumerate((5, 6)):
                _quad(bm, ph + across * 0.082 + Z * (0.11 - 0.22 * i), across.cross(Z), Z, 0.18, 0.18, mat)
    me = bpy.data.meshes.new(curve.name + " Signals")
    bm.to_mesh(me)
    bm.free()
    for mt in signal_materials():
        me.materials.append(mt)
    ob = _own_object(curve, "Signals", me)
    ob.hide_render = ob.hide_viewport = not any_
    # light states over the scene's frames (all crossings of a road share one object: the first
    # crossing with lights drives it; crossings with their own timing get their own object later)
    sc = bpy.context.scene
    fps = sc.render.fps / sc.render.fps_base
    crs = [c for c in r.crossings if c.signals]
    if ob.animation_data:
        ob.animation_data_clear()
    for k in ("r", "a", "g", "pr", "pg"):
        ob[k] = 0.0
    if not crs:
        return ob
    cr = crs[0]
    keys = {k: [] for k in ("r", "a", "g", "pr", "pg")}
    prev = None
    for f in range(sc.frame_start - 1, sc.frame_end + 2):
        car, walk = signal_state(cr, (f - sc.frame_start) / fps)
        st = (car, walk)
        if st != prev:
            vals = {"r": car == "R", "a": car == "A", "g": car == "G", "pr": walk == "R", "pg": walk == "G"}
            for k, v in vals.items():
                keys[k].append((float(f), 1.0 if v else 0.0))
            prev = st
    _keys(ob, {('["%s"]' % k, 0): v for k, v in keys.items()}, constant=True)
    return ob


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


# ---------------------------------------------------------------- cars

class Car:
    __slots__ = ("id", "d", "k", "s", "v", "a", "v0", "kind", "L", "W", "lc", "brake", "frames", "obj", "colour",
                 "next_check", "born")


def simulate(curve, line, frames, fps, rng):
    """Drive the cars; returns every car with its frames: (frame, x, y, z, yaw, brake, ind_l, ind_r)."""
    r = curve.traffic_road
    lanes = lanes_of(r)
    offs = {(d, k): o for d, k, o in lanes}
    nl = r.lanes
    Lr = line.length
    cyc = line.cyclic
    vmax = r.speed / 3.6
    weights = [t[7] for t in CAR_TYPES]
    f0, f1 = frames
    sub = 2
    dt = 1.0 / fps / sub
    warm = 0.0 if r.flow <= 0 else (min(240.0, 1.3 * Lr / max(1.0, vmax) + 20.0) if not cyc else 20.0)
    t, t_end = -warm, (f1 - f0) / fps
    cars, done = [], []
    ids = [0]
    right_is_up = r.drive == 'RIGHT'      # k grows towards the kerb: that is the car's right side

    def new_car(d, k, s, v):
        c = Car()
        c.id = ids[0]; ids[0] += 1
        typ = rng.choices(CAR_TYPES, weights)[0]
        c.kind, c.L, c.W = typ[0], typ[1], typ[2]
        c.d, c.k, c.s, c.v, c.a = d, k, s, v, 0.0
        c.v0 = vmax * rng.uniform(0.88, 1.06)
        c.lc = None
        c.brake = False
        c.frames = []
        c.colour = rng.choice(COLOURS)
        c.next_check = t + rng.uniform(0.0, 1.0)
        c.born = t
        return c

    def in_lane(c, d, k):
        if c.d != d:
            return False
        if c.k == k:
            return True
        return c.lc is not None and c.lc["from"] == k and t >= c.lc["t0"] + LC_SIGNAL

    by_lane = {}

    def sort_lanes():
        by_lane.clear()
        for d, k, _ in lanes:
            by_lane[(d, k)] = [o for o in cars if in_lane(o, d, k)]

    def leader(c, d, k, ahead=True):
        """The nearest car ahead (or behind) in a lane and the bumper gap to it."""
        best, bd = None, 1e9
        for o in by_lane.get((d, k), ()):
            if o is c:
                continue
            ds = (o.s - c.s) if ahead else (c.s - o.s)
            if cyc:
                ds %= Lr
            elif ds < 0.0 or (ds == 0.0 and o.id < c.id):
                continue
            if ds < bd:
                best, bd = o, ds
        if best is None:
            return None, 1e9
        return best, bd - (c.L + best.L) / 2

    def idm(v, v0, gap, dv):
        ss = GAP0 + max(0.0, v * HEADWAY + v * dv / (2 * math.sqrt(ACC * DEC)))
        return ACC * (1 - (v / max(0.1, v0)) ** 4 - (ss / max(0.1, gap)) ** 2)

    # a closed road starts full; an open one fills up during the warm-up
    if cyc and r.flow > 0:
        per = max(1, int(Lr * min(0.12, r.flow / 60.0 / max(1.0, vmax) * 3.0)))
        for d, k, _ in lanes:
            for i in range(per):
                cars.append(new_car(d, k, Lr * (i + rng.uniform(0.0, 0.4)) / per, vmax * 0.6))
    arrive = {(d, k): t + rng.expovariate(max(1e-6, r.flow / 60.0)) for d, k, _ in lanes} if r.flow > 0 else {}

    step = 0
    while t <= t_end + 1e-9:
        # arrivals (open roads)
        if not cyc:
            for (d, k), ta in list(arrive.items()):
                if t >= ta:
                    last, g = None, 1e9
                    for o in cars:
                        if in_lane(o, d, k) and o.s - o.L / 2 < g:
                            last, g = o, o.s - o.L / 2
                    if last is None or g > 12.0 + (last.v * 1.0):
                        v = vmax if last is None else min(vmax, last.v + 1.0)
                        cars.append(new_car(d, k, -2.5, v))
                        arrive[(d, k)] = t + max(1.5, rng.expovariate(r.flow / 60.0))
        sort_lanes()
        # lane changes: pass a slow car, then move back towards the kerb
        if nl > 1:
            for c in cars:
                if c.lc is not None or t < c.next_check:
                    continue
                c.next_check = t + 1.0
                near_stop = any(0.0 < stop_s(line, cr, c.d) - c.s < 45.0 for cr in r.crossings)
                if near_stop or c.v < 3.0:
                    continue
                ld, lg = leader(c, c.d, c.k)
                options = []
                if ld is not None and lg < 35.0 and ld.v < 0.9 * c.v0:
                    if c.k > 0:
                        options.append(c.k - 1)
                if c.k < nl - 1 and (ld is None or lg > 50.0 or ld.v > c.v0 * 0.95):
                    options.append(c.k + 1)
                for k2 in options:
                    nd, ng = leader(c, c.d, k2)
                    fo, fg = leader(c, c.d, k2, ahead=False)
                    if ng < max(12.0, c.v * 1.2) or fg < max(9.0, (fo.v if fo else 0.0) * 1.2):
                        continue
                    if k2 < c.k and nd is not None and nd.v < (ld.v if ld else 99) + 1.0:
                        continue
                    if rng.random() < 0.5:
                        c.lc = {"from": c.k, "to": k2, "t0": t}
                        break
        sort_lanes()
        # accelerations
        for c in cars:
            if c.lc is not None and t >= c.lc["t0"] + LC_SIGNAL:
                k_set = (c.lc["from"], c.lc["to"])
            elif c.lc is not None:
                k_set = (c.lc["from"],)
            else:
                k_set = (c.k,)
            acc = idm(c.v, c.v0, 1e9, 0.0)
            for kk in k_set:
                o, g = leader(c, c.d, kk)
                if o is not None:
                    acc = min(acc, idm(c.v, c.v0, g, c.v - o.v))
            for cr in r.crossings:
                car_st, _ = signal_state(cr, t)
                if car_st == "G":
                    continue
                gap = stop_s(line, cr, c.d) - (c.s + c.L / 2)
                if gap < -0.5 or gap > 120.0:
                    continue
                if car_st == "A" and c.v * c.v / (2 * 3.5) > gap + 1.0:
                    continue                             # too close to stop: drive on through amber
                acc = min(acc, idm(c.v, c.v0, max(0.05, gap + GAP0 - 0.3), c.v))
            c.a = max(-8.0, acc)
        for c in cars:
            v = max(0.0, c.v + c.a * dt)
            c.s += (c.v + v) / 2 * dt
            c.v = v
            if cyc:
                c.s %= Lr
            if c.lc is not None and t >= c.lc["t0"] + LC_SIGNAL + LC_MOVE:
                c.k = c.lc["to"]
            if c.lc is not None and t >= c.lc["t0"] + LC_SIGNAL + LC_MOVE + 0.6:
                c.lc = None
            on = c.a < -0.6 or c.v < 0.5               # slowing hard, or standing
            off = c.a > -0.15 and c.v > 0.8
            c.brake = True if on else (False if off else c.brake)
        # leaving the road
        if not cyc:
            gone = [c for c in cars if c.s - c.L / 2 > Lr + 1.0]
            for c in gone:
                cars.remove(c)
                done.append(c)
        # record at frames
        if step % sub == 0 and t >= -1e-9:
            frame = f0 + int(round(t * fps))
            for c in cars:
                lat = offs[(c.d, c.k)]
                yaw_extra = 0.0
                il = ir = 0.0
                if c.lc is not None:
                    o0, o1 = offs[(c.d, c.lc["from"])], offs[(c.d, c.lc["to"])]
                    x = (t - c.lc["t0"] - LC_SIGNAL) / LC_MOVE
                    if 0.0 <= x <= 1.0:
                        e = x * x * (3 - 2 * x)
                        lat = o0 + (o1 - o0) * e
                        de = 6 * x * (1 - x) / LC_MOVE
                        yaw_extra = math.atan2((o1 - o0) * de * c.d, max(1.0, c.v))
                    elif x < 0:
                        lat = o0
                    blink = 1.0 if ((t - c.lc["t0"]) * BLINK * 2) % 2 < 1 else 0.0
                    to_right = (c.lc["to"] > c.lc["from"]) == right_is_up
                    il, ir = (0.0, blink) if to_right else (blink, 0.0)
                sr = c.s if c.d > 0 else Lr - c.s
                p, tt, n = line.at(sr)
                pos = p + n * lat
                yaw = math.atan2(tt.y, tt.x) + (0.0 if c.d > 0 else math.pi) + yaw_extra
                c.frames.append((frame, pos.x, pos.y, pos.z, yaw, 1.0 if c.brake else 0.0, il, ir))
        t += dt
        step += 1
    return [c for c in done + cars if c.frames]


def build_cars(curve, line):
    r = curve.traffic_road
    sc = bpy.context.scene
    fps = sc.render.fps / sc.render.fps_base
    col_name = "%s Cars" % curve.name
    col = bpy.data.collections.get(col_name)
    if col is None:
        col = bpy.data.collections.new(col_name)
        _root().children.link(col)
    col["traffic_road"] = curve.name
    for o in list(col.objects):
        act = o.animation_data.action if o.animation_data else None
        bpy.data.objects.remove(o)
        if act is not None and act.users == 0:
            bpy.data.actions.remove(act)
    rng = random.Random(r.seed * 7919 + 17)
    cars = simulate(curve, line, (sc.frame_start, sc.frame_end), fps, rng)
    for c in cars:
        ob = bpy.data.objects.new("%s car %03d" % (curve.name, c.id), car_mesh(c.kind))
        col.objects.link(ob)
        ob.color = (*c.colour, 1.0)
        ob["traffic_road"] = curve.name
        ob["traffic_kind"] = "Car"
        ob["lights"] = 1.0 if r.lights else 0.0
        for k in ("brake", "ind_l", "ind_r"):
            ob[k] = 0.0
        fr = c.frames
        x0 = fr[0]
        ob.location = x0[1:4]
        ob.rotation_euler = (0, 0, x0[4])
        # unwrap yaw so it turns the short way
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
        if first > sc.frame_start:
            vis.append((float(first - 1), 1.0))
        vis.append((float(first), 0.0))
        if last < sc.frame_end:
            vis.append((float(last + 1), 1.0))
        steps[("hide_render", 0)] = vis
        steps[("hide_viewport", 0)] = vis
        _keys(ob, steps, constant=True)
    col["traffic_cars"] = len(cars)
    LAST[curve.name] = cars
    return col, cars


def rebuild(curve):
    global _BUSY
    if _BUSY:
        return None
    _BUSY = True
    try:
        line = Line(curve)
        road = build_road(curve, line)
        build_signals(curve, line)
        col, cars = build_cars(curve, line)
        curve["traffic_length"] = line.length
        return road
    finally:
        _BUSY = False


def remove_road(curve):
    for o in [o for o in bpy.data.objects if o.get("traffic_road") == curve.name]:
        data = o.data
        bpy.data.objects.remove(o)
        if isinstance(data, bpy.types.Mesh) and data.users == 0 and not data.name.startswith("Traffic Car "):
            bpy.data.meshes.remove(data)
    col = bpy.data.collections.get("%s Cars" % curve.name)
    if col is not None:
        bpy.data.collections.remove(col)
    curve.traffic_road.enabled = False


# ---------------------------------------------------------------- operators and panel

def _road_curve(context):
    ob = context.active_object
    if ob is None:
        return None
    if ob.type == 'CURVE':
        return ob
    name = ob.get("traffic_road")
    c = bpy.data.objects.get(name) if name else None
    return c if c is not None and c.type == 'CURVE' else None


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
        curve = context.active_object
        r = curve.traffic_road
        r.enabled = True
        try:
            rebuild(curve)
        except Exception as e:
            self.report({'ERROR'}, str(e))
            return {'CANCELLED'}
        return {'FINISHED'}


class TRAFFIC_OT_update(bpy.types.Operator):
    """Build the road and drive its cars again (after moving the curve or changing the frames)"""
    bl_idname = "traffic.update"
    bl_label = "Update Road"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        c = _road_curve(context)
        return c is not None and c.traffic_road.enabled

    def execute(self, context):
        rebuild(_road_curve(context))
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
        s = line.nearest(context.scene.cursor.location)
        s = min(max(s, ZEBRA + 8.0), max(ZEBRA + 8.0, line.length - ZEBRA - 8.0))
        _BUSY = True
        try:
            cr = curve.traffic_road.crossings.add()
            cr.s = s
        finally:
            _BUSY = False
        rebuild(curve)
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
        rebuild(curve)
        return {'FINISHED'}


class TRAFFIC_PT_road(bpy.types.Panel):
    bl_label = "Traffic"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "Traffic"

    def draw(self, context):
        lay = self.layout
        curve = _road_curve(context)
        if curve is None:
            lay.label(text="Select a curve to make a road")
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
        cars = bpy.data.collections.get("%s Cars" % curve.name)
        lay.label(text="%.0f m, %d cars" % (curve.get("traffic_length", 0.0), cars.get("traffic_cars", 0) if cars else 0))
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
        row = lay.row(align=True)
        row.operator("traffic.update", icon='FILE_REFRESH')
        row.operator("traffic.remove_road", icon='TRASH', text="")


CLASSES = (TrafficCrossing, TrafficRoad, TRAFFIC_OT_new_road, TRAFFIC_OT_update, TRAFFIC_OT_remove_road,
           TRAFFIC_OT_add_crossing, TRAFFIC_OT_remove_crossing, TRAFFIC_PT_road)


def register():
    for c in CLASSES:
        bpy.utils.register_class(c)
    bpy.types.Object.traffic_road = PointerProperty(type=TrafficRoad)


def unregister():
    del bpy.types.Object.traffic_road
    for c in reversed(CLASSES):
        bpy.utils.unregister_class(c)
