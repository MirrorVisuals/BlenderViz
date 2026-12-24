"""BlenderViz traffic: roads, junctions, cars and traffic lights.

Draw curves and press New Road: each becomes a street with lanes both ways, kerbs and pavements,
and fills with cars. Where two roads cross or meet, Add Junction makes a junction: the roads are
cut back, the corners get kerbs, and cars turn left, right or go straight on, signalling before
they turn. With lights each arm gets green in turn, then the pedestrians on all crossings;
without lights cars take turns. Add a crossing and a street gets a zebra and lights mid-block.
Cars follow each other, stop at red (brake lights on), and on streets with more than one lane
each way overtake and move back, signalling first. Cars are simple boxes for now.
"""
import array
import bisect
import functools
import math
import os
import random

import bpy
import bmesh
from bpy.props import (BoolProperty, CollectionProperty, EnumProperty, FloatProperty, FloatVectorProperty,
                       IntProperty, PointerProperty, StringProperty)
from mathutils import Matrix, Vector

ROOT = "Traffic"
STEP = 0.5                      # road sampling, metres
TURN_ACC = 2.5                  # sideways acceleration cars allow themselves through junction turns, m/s2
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
# the bike (with its rider), as a car type: never picked for a car lane, only on cycle lanes
BIKE_TYPE = ("bike", 1.8, 0.65, 1.75, 0.0, 1.0, 1.0, 0)
BIKE_SPEED = 5.0                # m/s, about 18 km/h
# the bus (the built-in one; a bus model brings its own length and width)
BUS_TYPE = ("bus", 12.0, 2.55, 3.1, 0.0, 1.0, 1.0, 0)
BUS_DWELL = 20.0                # seconds at each stop
# the tram (built-in: a 30 m low-floor tram in five sections; a tram model brings its own size)
TRAM_TYPE = ("tram", 30.0, 2.4, 3.4, 0.0, 1.0, 1.0, 0)
TRAM_GAUGE = 1.435              # m between the rails
TRAM_SEP = 3.2                  # m between the two tracks' centres (one each way), in the middle of a street
TRAM_BED = 2.95                 # from the street's centre to the kerb of the tram bed
# car paints, roughly as common as on the road (whites, greys, blacks and silvers most)
COLOURS = ((0.85, 0.85, 0.85), (0.78, 0.78, 0.75), (0.92, 0.91, 0.88), (0.03, 0.03, 0.035), (0.015, 0.015, 0.02),
           (0.45, 0.46, 0.48), (0.22, 0.23, 0.25), (0.12, 0.13, 0.14), (0.55, 0.57, 0.60), (0.65, 0.66, 0.68),
           (0.05, 0.09, 0.22), (0.02, 0.05, 0.14), (0.10, 0.22, 0.45), (0.45, 0.04, 0.03), (0.25, 0.02, 0.02),
           (0.10, 0.18, 0.12), (0.04, 0.09, 0.07), (0.30, 0.22, 0.14), (0.55, 0.47, 0.35), (0.06, 0.20, 0.24),
           (0.60, 0.45, 0.02), (0.55, 0.20, 0.02), (0.18, 0.10, 0.22), (0.35, 0.38, 0.30))
# IDM
ACC, DEC, GAP0, HEADWAY = 1.5, 2.2, 2.0, 1.3


def car_types(scene):
    """The car types for this scene: the built-in ones and the loaded car models (Car Models)."""
    try:
        import viz_traffic_models as VM
        models = VM.model_types(scene)
    except Exception:
        models = []
    if models and scene.viz_car_models_only:
        return list(models)
    return list(CAR_TYPES) + models


def sim_types(scene):
    """The car types, then the bike, the bus and the tram."""
    return car_types(scene) + [BIKE_TYPE, bus_type(scene), tram_type(scene)]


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


def _night_glow(name, base, k, colour, rough=0.3):
    """A lamp that burns with the scene's Night Lights (0..1)."""
    m = bpy.data.materials.get(name)
    if m is None:
        m = _material(name, base, rough, [("traffic_night", k)], colour)
        next(n for n in m.node_tree.nodes if n.type == 'ATTRIBUTE').attribute_type = 'VIEW_LAYER'
    return m


def _pane(name, base, alpha):
    """Thin glass one sees through, with reflections."""
    m = bpy.data.materials.get(name)
    if m is None:
        m = _material(name, base, 0.04)
        b = m.node_tree.nodes.get("Principled BSDF")
        b.inputs["Alpha"].default_value = alpha
        m.surface_render_method = 'BLENDED'
        m.diffuse_color = (*base, max(0.3, alpha))
    return m


def detailed_signal_materials():
    """The materials of the signals of `_viz_street`: the simple signals' and three more."""
    return signal_materials() + [
        _material("Traffic Signal Board", (0.75, 0.75, 0.74), 0.5),
        _material("Traffic Signal Button", (0.80, 0.45, 0.02), 0.45),
        _material("Traffic Signal Dark Lens", (0.012, 0.012, 0.014), 0.15),
    ]


def stop_materials():
    """The materials of the shelters and stop signs of `_viz_street`."""
    return [
        _material("Traffic Shelter Frame", (0.12, 0.13, 0.14), 0.4, metal=0.6),
        _pane("Traffic Shelter Pane", (0.55, 0.65, 0.66), 0.16),
        _material("Traffic Bus Stop Blue", (0.012, 0.11, 0.36), 0.4),
        _material("Traffic Tram Stop Red", (0.38, 0.02, 0.03), 0.4),
        _material("Traffic Bench Wood", (0.30, 0.15, 0.065), 0.55),
        _night_glow("Traffic Poster", (0.75, 0.42, 0.22), 0.8, (0.75, 0.42, 0.22), 0.35),
        _night_glow("Traffic Shelter Lamp", (0.85, 0.85, 0.82), 9.0, (1.0, 0.92, 0.80)),
        _material("Traffic Stop White", (0.75, 0.75, 0.74), 0.5),
        _material("Traffic Tactile Paving", (0.50, 0.47, 0.38), 0.8),
        _material("Traffic Stop Screen", (0.012, 0.012, 0.014), 0.2),
        _material("Traffic Stop Letters", (1.0, 0.42, 0.03), 0.5, [("letters", 2.5)], (1.0, 0.42, 0.03)),
        _material("Traffic Bin", (0.045, 0.055, 0.05), 0.5),
    ]


def city_bus_materials():
    """The materials of the city bus of `_viz_street`: a car's and those of a bus."""
    return car_materials() + [
        _pane("Traffic Bus Window", (0.02, 0.03, 0.03), 0.42),
        _material("Traffic Bus Trim", (0.025, 0.025, 0.027), 0.5),
        _material("Traffic Bus Inside", (0.32, 0.33, 0.35), 0.7),
        _material("Traffic Bus Seat", (0.03, 0.10, 0.28), 0.85),
        _material("Traffic Bus Rail", (0.75, 0.45, 0.03), 0.3),
        _night_glow("Traffic Bus Lamp", (0.85, 0.85, 0.82), 5.0, (1.0, 0.95, 0.88)),
        _material("Traffic Bus Display", (0.010, 0.010, 0.012), 0.12),
        _material("Traffic Bus Letters", (1.0, 0.45, 0.04), 0.5, [("lights", 3.0)], (1.0, 0.45, 0.04)),
        _material("Traffic Bus Rim", (0.50, 0.51, 0.53), 0.35, metal=0.9),
        _material("Traffic Bus White", (0.75, 0.75, 0.74), 0.5),
        _material("Traffic Bus Accent", (0.015, 0.13, 0.38), 0.3),
    ]


def lamp_materials():
    return [
        _material("Traffic Lamp Pole", (0.10, 0.11, 0.12), 0.4, metal=0.6),
        _night_glow("Traffic Lamp Light", (0.8, 0.8, 0.76), 30.0, (1.0, 0.80, 0.55)),
        _material("Traffic Lamp Dark", (0.03, 0.03, 0.032), 0.5),
    ]


def street_mesh(name, parts, materials):
    """A mesh of parts made in C++ (`_viz_street`): [(kind, (a, b, c, d), origin, forward), ...]."""
    import _viz_street
    co, st, cv, mi, sm = _viz_street.build([(k, tuple(float(v) for v in a), tuple(o), tuple(f))
                                            for k, a, o, f in parts])
    me = bpy.data.meshes.new(name)
    me.vertices.add(len(co) // 12)
    me.vertices.foreach_set("co", array.array('f', co))
    me.loops.add(len(cv) // 4)
    me.loops.foreach_set("vertex_index", array.array('i', cv))
    me.polygons.add(len(st) // 4)
    me.polygons.foreach_set("loop_start", array.array('i', st))
    me.polygons.foreach_set("material_index", array.array('i', mi))
    me.polygons.foreach_set("use_smooth", array.array('b', sm))
    me.update(calc_edges=True)
    me.set_sharp_from_angle(angle=math.radians(38.0))
    for m in materials:
        me.materials.append(m)
    return me


def detailed(scene):
    """The street furniture is the detailed kind (else the simple boxes)."""
    return scene.traffic_street_style == 'DETAILED'


def night_light(name, kind, watts, colour, **settings):
    """A lamp shared by many objects (of every scene), its power following the scene's Night Lights."""
    la = bpy.data.lights.get(name)
    if la is not None:
        return la
    la = bpy.data.lights.new(name, kind)
    la.color = colour
    for k, v in settings.items():
        setattr(la, k, v)
    la["watts"] = float(watts)
    drv = la.driver_add("energy").driver
    drv.type = 'SCRIPTED'
    v = drv.variables.new()
    v.name = "n"
    v.type = 'CONTEXT_PROP'                 # of the scene being drawn or rendered, whichever that is
    v.targets[0].context_property = 'ACTIVE_SCENE'
    v.targets[0].data_path = "traffic_night"
    v = drv.variables.new()
    v.name = "w"
    v.targets[0].id_type = 'LIGHT'
    v.targets[0].id = la
    v.targets[0].data_path = '["watts"]'
    drv.expression = "n * w"
    return la


def road_materials():
    return [
        _material("Traffic Asphalt", (0.045, 0.045, 0.05), 0.85),
        _material("Traffic Pavement", (0.32, 0.31, 0.30), 0.8),
        _material("Traffic Kerb", (0.45, 0.45, 0.44), 0.7),
        _material("Traffic Marking", (0.8, 0.8, 0.78), 0.6),
        _material("Traffic Cycle Lane", (0.16, 0.035, 0.03), 0.85),
        _material("Traffic Tram Bed", (0.085, 0.083, 0.08), 0.9),
        _material("Traffic Verge", (0.05, 0.09, 0.025), 0.95),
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


def _limb(bm, p0, p1, w, mat, d=None):
    """A square bar from p0 to p1, w thick (d deep, across; default w)."""
    ax = p1 - p0
    L = ax.length
    if L < 1e-6:
        return
    f = ax / L
    side = f.cross(Vector((0, 0, 1)))
    if side.length < 1e-6:
        side = Vector((0, 1, 0))
    side.normalize()
    up = side.cross(f)
    _box(bm, (p0 + p1) / 2, (f, side, up), (L, d if d is not None else w, w), mat)


def _round(bm, p0, p1, r, mat, flat=1.0):
    """A rounded limb from p0 to p1 (radius r; flat > 1: wider across than deep), ends capped by balls."""
    ax = p1 - p0
    L = ax.length
    if L < 1e-6:
        return
    q = ax.normalized().to_track_quat('Z', 'X')
    m = Matrix.Translation((p0 + p1) / 2) @ q.to_matrix().to_4x4() @ Matrix.Diagonal((1.0, flat, 1.0, 1.0))
    res = bmesh.ops.create_cone(bm, cap_ends=False, segments=10, radius1=r, radius2=r, depth=L, matrix=m)
    faces = {f for v in res["verts"] for f in v.link_faces}
    for e in (p0, p1):
        b = bmesh.ops.create_uvsphere(bm, u_segments=10, v_segments=6, radius=r,
                                      matrix=Matrix.Translation(e) @ q.to_matrix().to_4x4() @ Matrix.Diagonal((1.0, flat, 1.0, 1.0)))
        faces |= {f for v in b["verts"] for f in v.link_faces}
    for f in faces:
        f.material_index = mat
    for f in faces:
        f.smooth = True


def bike_mesh():
    """A bike with its rider (a stand-in): forward +X, left +Y, wheels on z = 0, centred."""
    name = "Traffic Bike"
    me = bpy.data.meshes.get(name)
    if me is not None:
        return me
    bm = bmesh.new()
    V = Vector
    R = 0.34
    back, front = V((-0.52, 0, R)), V((0.52, 0, R))
    for c in (back, front):
        # tyre and rim, a hub and spokes
        n = 28
        ring = [c + V((math.cos(2 * math.pi * k / n), 0, math.sin(2 * math.pi * k / n))) * (R - 0.02) for k in range(n)]
        for k in range(n):
            _limb(bm, ring[k], ring[(k + 1) % n], 0.045, 2, d=0.035)
        rim = [c + (q - c) * 0.88 for q in ring]
        for k in range(n):
            _limb(bm, rim[k], rim[(k + 1) % n], 0.018, 1)
        _limb(bm, c + V((0, -0.05, 0)), c + V((0, 0.05, 0)), 0.04, 1)
        for k in range(0, n, 2):
            _limb(bm, c, rim[k], 0.004, 1)
    crank, seat, head = V((-0.05, 0, 0.32)), V((-0.2, 0, 0.88)), V((0.38, 0, 0.92))
    for p0, p1 in ((back, crank), (back, seat), (crank, seat), (crank, head + V((-0.04, 0, -0.12))),
                   (seat, head + V((-0.03, 0, -0.04))), (head, front), (head, head + V((-0.03, 0, 0.12)))):
        _limb(bm, p0, p1, 0.035, 0)
    _limb(bm, head + V((-0.06, 0.24, 0.12)), head + V((-0.06, -0.24, 0.12)), 0.03, 2)       # handlebar
    _box(bm, seat + V((0, 0, 0.04)), (V((1, 0, 0)), V((0, 1, 0)), V((0, 0, 1))), (0.24, 0.13, 0.05), 2)
    _rider(bm, seat, head, crank, 3)
    me = bpy.data.meshes.new(name)
    bm.to_mesh(me)
    bm.free()
    for m in _bike_materials() + _rider_materials():
        me.materials.append(m)
    return me


def _bike_materials():
    return [_material("Traffic Bike Frame", (0.02, 0.02, 0.022), 0.35, metal=0.3),
            _material("Traffic Bike Steel", (0.6, 0.6, 0.62), 0.3, metal=1.0),
            _material("Traffic Tyre", (0.02, 0.02, 0.02), 0.8)]


def _rider_materials():
    return [_material("Traffic Rider Jacket", (0.5, 0.5, 0.5), 0.7, obj_colour=True),
            _material("Traffic Rider Skin", (0.55, 0.38, 0.28), 0.6),
            _material("Traffic Rider Trousers", (0.05, 0.06, 0.09), 0.8)]


def _rider(bm, seat, head, crank, m0):
    """A rider (a stand-in) on a bike: hips over the saddle (`seat`, just under its top), hands on the
    bars (`head` + (-0.06, 0, 0.12) and 0.2 either side), feet on the pedals round `crank`; its
    materials jacket, skin, trousers from m0 on (shoes: m0 - 1)."""
    V = Vector
    hip = seat + V((0.02, 0, 0.1))
    sh = hip + V((0.3, 0, 0.49))
    _round(bm, hip, sh, 0.15, m0, flat=1.25)
    nk = sh + V((0.05, 0, 0.1))
    _round(bm, sh, nk, 0.05, m0 + 1)
    res = bmesh.ops.create_uvsphere(bm, u_segments=12, v_segments=8, radius=0.11,
                                    matrix=Matrix.Translation(nk + V((0.04, 0, 0.12))))
    for f in {f for v in res["verts"] for f in v.link_faces}:
        f.material_index = m0 + 1
    for sg in (1, -1):
        y = V((0, sg, 0))
        elbow = (sh + y * 0.19).lerp(head + V((-0.06, 0, 0.12)) + y * 0.2, 0.5) + V((-0.02, 0, -0.06)) + y * 0.03
        _round(bm, sh + y * 0.19, elbow, 0.045, m0)                                         # arms
        _round(bm, elbow, head + V((-0.06, 0, 0.12)) + y * 0.2, 0.038, m0)
        knee = crank + V((0.25, 0, 0.3)) + y * 0.13
        foot = crank + V((0.1 * sg, 0, 0.12 * sg)) + y * 0.13
        _round(bm, hip + y * 0.1, knee, 0.075, m0 + 2)
        _round(bm, knee, foot, 0.055, m0 + 2)
        _box(bm, foot + V((0.04, 0, -0.03)), (V((1, 0, 0)), V((0, 1, 0)), V((0, 0, 1))), (0.24, 0.1, 0.08),
             m0 - 1)


def bike_model_mesh(scene):
    """The bike: the scene's bike model with a rider on it, else the built-in bike and rider."""
    path = bpy.path.abspath(scene.traffic_bike_model) if scene.traffic_bike_model else ""
    if not (path and os.path.isfile(path)):
        return bike_mesh()
    flip = scene.traffic_bike_flip
    name = "Traffic Bike Model"
    me = bpy.data.meshes.get(name)
    if me is not None and me.get("src") == path and bool(me.get("flip")) == flip and me.get("rider"):
        return me
    try:
        me = _load_bus_model(path, flip, name, (1.4, 2.2), wide=None)
    except Exception as ex:
        print("traffic: model not loaded:", path, ex)
        me = None
    if me is None:
        return bike_mesh()
    # The rider: hips on the saddle (the top of the back half), hands on the bars (the top of the front
    # half), feet round the bottom bracket below the saddle.
    V = Vector
    L = me["L"]
    back = [v.co for v in me.vertices if v.co.x < -0.05 * L]
    front = [v.co for v in me.vertices if v.co.x > 0.1 * L]
    if not back or not front:
        return me
    sad = max(back, key=lambda c: c.z)
    bar = max(front, key=lambda c: c.z)
    seat = V((sad.x, 0.0, sad.z - 0.065))
    head = V((bar.x + 0.06, 0.0, bar.z - 0.14))
    crank = V((seat.x + 0.15, 0.0, 0.32))
    bm = bmesh.new()
    bm.from_mesh(me)
    n = len(me.materials)
    _rider(bm, seat, head, crank, n + 1)          # (shoes: n, a dark frame material)
    bm.to_mesh(me)
    bm.free()
    for m in [_bike_materials()[0]] + _rider_materials():
        me.materials.append(m)
    me["rider"] = True
    return me


def _user_model(path, flip, name, size):
    """A vehicle model of the user's (its meshes joined, the long way along +X, on z = 0, centred),
    cached as the mesh `name`; None if there is none or it does not load."""
    path = bpy.path.abspath(path) if path else ""
    if not (path and os.path.isfile(path)):
        return None
    me = bpy.data.meshes.get(name)
    if me is not None and me.get("src") == path and bool(me.get("flip")) == flip:
        return me
    try:
        return _load_bus_model(path, flip, name, size)
    except Exception as ex:
        print("traffic: model not loaded:", path, ex)
        return None


def bus_mesh(scene):
    """The bus: the scene's bus model, else a built-in one."""
    return (_user_model(scene.traffic_bus_model, scene.traffic_bus_flip, "Traffic Bus Model", (3.0, 25.0))
            or (_city_bus(scene) if detailed(scene) else _bus_standin()))


def tram_mesh(scene):
    """The tram: the scene's tram model, else a built-in one."""
    return (_user_model(scene.traffic_tram_model, scene.traffic_tram_flip, "Traffic Tram Model", (12.0, 60.0))
            or _tram_standin())


def tram_type(scene):
    """The tram as a car type, with the size of the tram model if there is one."""
    me = tram_mesh(scene)
    if me.get("L"):
        return ("tram", me["L"], min(me["W"], 2.65)) + TRAM_TYPE[3:]
    return TRAM_TYPE


def bus_type(scene):
    """The bus as a car type, with the size of the bus model if there is one."""
    me = bus_mesh(scene)
    if me.get("L"):
        return ("bus", me["L"], min(me["W"], 2.6)) + BUS_TYPE[3:]    # (without the mirrors)
    return BUS_TYPE


def _load_bus_model(path, flip, name="Traffic Bus Model", fit=(3.0, 25.0), wide=(1.8, 3.3, 2.55)):
    ext = os.path.splitext(path)[1].lower()
    before = set(bpy.data.objects)
    if ext == ".obj":
        bpy.ops.wm.obj_import(filepath=path)
    elif ext == ".fbx":
        bpy.ops.import_scene.fbx(filepath=path)
    elif ext in (".glb", ".gltf"):
        bpy.ops.import_scene.gltf(filepath=path)
    elif ext == ".blend":
        with bpy.data.libraries.load(path) as (src, dst):
            dst.objects = list(src.objects)
        for o in dst.objects:
            if o is not None:
                bpy.context.scene.collection.objects.link(o)
        bpy.context.view_layer.update()           # (where its parts are is not stored in the file)
    else:
        return None
    new = [o for o in bpy.data.objects if o not in before]
    # Leave out what comes with the vehicle but is not it: loose lines (no faces), and flat sheets far
    # longer than the vehicle (a stretch of track or road it was shown on).
    boxes = {}
    for o in new:
        if o.type == 'MESH' and len(o.data.polygons):
            ws = [o.matrix_world @ Vector(c) for c in o.bound_box]
            boxes[o] = [max(w[i] for w in ws) - min(w[i] for w in ws) for i in range(3)]
    solid = [b for b in boxes.values() if min(b) >= 0.15]
    longest = max((max(b) for b in solid), default=0.0)
    keep_obs = {o for o, b in boxes.items() if not (min(b) < 0.15 and longest > 0.0 and max(b) > 1.3 * longest)}
    bm = bmesh.new()
    mats = []
    try:
        for o in new:
            if o.type != 'MESH' or o not in keep_obs:
                continue
            me2 = o.data.copy()
            me2.transform(o.matrix_world)
            n0 = len(bm.faces)
            remap = []
            for m in me2.materials:
                if m not in mats:
                    mats.append(m)
                remap.append(mats.index(m))
            bm.from_mesh(me2)
            bm.faces.ensure_lookup_table()
            for f in bm.faces[n0:]:
                f.material_index = remap[f.material_index] if f.material_index < len(remap) else 0
            bpy.data.meshes.remove(me2)
    finally:
        for o in new:
            bpy.data.objects.remove(o)
    if not bm.verts:
        bm.free()
        return None
    # The long way along X, up along Z (a model saved with another axis up turned upright), the front
    # at +X (flip: the other end is the front), on the ground, centred. Which way is up: a vehicle is
    # the same on its left and right, but not top and bottom, where most of its detail is (wheels).
    co = [v.co.copy() for v in bm.verts]
    lo3 = [min(c[i] for c in co) for i in range(3)]
    hi3 = [max(c[i] for c in co) for i in range(3)]
    ext = [hi3[i] - lo3[i] for i in range(3)]
    mean = [sum(c[i] for c in co) / len(co) for i in range(3)]
    ln = max(range(3), key=lambda i: ext[i])
    rest = [i for i in range(3) if i != ln]
    lean = {i: (mean[i] - (lo3[i] + hi3[i]) / 2) / max(ext[i], 1e-6) for i in rest}
    up = max(rest, key=lambda i: abs(lean[i]))
    up_v = Vector([0.0, 0.0, 0.0]); up_v[up] = 1.0 if lean[up] < 0 else -1.0
    ln_v = Vector([0.0, 0.0, 0.0]); ln_v[ln] = 1.0
    side_v = up_v.cross(ln_v)
    basis = Matrix((ln_v, side_v, up_v))          # rows: model axes that become X, Y, Z
    rot = basis.to_4x4()
    if flip:
        rot = Matrix.Rotation(math.pi, 4, 'Z') @ rot
    bmesh.ops.transform(bm, matrix=rot, verts=bm.verts)
    lo = Vector([min(v.co[i] for v in bm.verts) for i in range(3)])
    hi = Vector([max(v.co[i] for v in bm.verts) for i in range(3)])
    size = hi - lo
    # a model in other units (centimetres, millimetres, inches): the scale that makes it vehicle sized
    k = next((u for u in (1.0, 0.01, 0.001, 0.0254, 0.1) if fit[0] <= size.x * u <= fit[1]),
             (fit[0] + fit[1]) / 3.0 / max(size.x, 1e-6))
    if wide is None:
        if not fit[0] <= size.x * k <= fit[1]:
            k = (fit[0] + fit[1]) / 2 / max(size.x, 1e-6)
    elif not wide[0] <= size.y * k <= wide[1]:
        k = wide[2] / max(size.y, 1e-6)           # an odd scale: going by its width (a bus's, a tram's)
    bmesh.ops.transform(bm, matrix=Matrix.Diagonal((k, k, k, 1.0)) @ Matrix.Translation(
        (-(lo.x + hi.x) / 2, -(lo.y + hi.y) / 2, -lo.z)), verts=bm.verts)
    old = bpy.data.meshes.get(name)
    if old is not None:
        old.name = name + " Old"                  # (the new one is looked up by this name)
    me = bpy.data.meshes.new(name)
    bm.to_mesh(me)
    bm.free()
    for m in mats:
        me.materials.append(m)
    me["src"], me["flip"] = path, bool(flip)
    me["L"], me["W"] = size.x * k, size.y * k
    if old is not None and old.users == 0:
        bpy.data.meshes.remove(old)
    return me


def _city_bus(scene):
    """The detailed 12 m city bus, its doors on the side of the pavement."""
    left = any(c.traffic_road.bus and c.traffic_road.drive == 'LEFT' for c in _roads(scene))
    name = "Traffic City Bus " + ("L" if left else "R")
    me = bpy.data.meshes.get(name)
    if me is None:
        me = street_mesh(name, [("bus", (1 if left else 0, 0, 0, 0), (0, 0, 0), (1, 0, 0))], city_bus_materials())
    return me


def _bus_standin():
    """A plain 12 m city bus: body in the bus colour, a band of windows, wheels, lights."""
    name = "Traffic Bus"
    me = bpy.data.meshes.get(name)
    if me is not None:
        return me
    L, W, H = BUS_TYPE[1], BUS_TYPE[2], BUS_TYPE[3]
    bm = bmesh.new()
    X, Y, Z = Vector((1, 0, 0)), Vector((0, 1, 0)), Vector((0, 0, 1))
    ax = (X, Y, Z)
    _box(bm, Vector((0, 0, (0.32 + 1.05) / 2)), ax, (L, W, 1.05 - 0.32), 0)           # skirt
    _box(bm, Vector((0, 0, (2.55 + H) / 2)), ax, (L, W, H - 2.55), 0)                 # roof band
    _box(bm, Vector((0, 0, (1.05 + 2.55) / 2)), ax, (L - 0.1, W - 0.04, 1.5), 1)      # windows
    for x in (-L / 2 + 0.6, -L / 2 + 3.2, 0.5, L / 2 - 3.6, L / 2 - 0.25):             # pillars
        _box(bm, Vector((x, 0, 1.8)), ax, (0.18, W + 0.01, 1.5), 0)
    _box(bm, Vector((L / 2 + 0.01, 0, 1.55)), ax, (0.04, W - 0.25, 1.6), 1)          # windscreen
    for sg in (1, -1):
        _box(bm, Vector((L / 2 + 0.01, sg * (W / 2 - 0.25), 0.6)), ax, (0.03, 0.3, 0.15), 2)
        _box(bm, Vector((-L / 2 - 0.01, sg * (W / 2 - 0.25), 0.7)), ax, (0.03, 0.25, 0.35), 3)
        _box(bm, Vector((L / 2 - 0.3, sg * (W / 2 + 0.005), 0.75)), ax, (0.2, 0.02, 0.08), 4 if sg > 0 else 5)
        for x in (L / 2 - 2.6, -L / 2 + 3.4):
            m = Matrix.Translation(Vector((x, sg * (W / 2 - 0.35), 0.5))) @ Matrix.Rotation(math.pi / 2, 4, 'X')
            res = bmesh.ops.create_cone(bm, cap_ends=True, segments=20, radius1=0.5, radius2=0.5, depth=0.32, matrix=m)
            for f in {f for v in res["verts"] for f in v.link_faces}:
                f.material_index = 6
    me = bpy.data.meshes.new(name)
    bm.to_mesh(me)
    bm.free()
    for m in car_materials():
        me.materials.append(m)
    return me


TRAM_SECTIONS = (7.0, 4.6, 6.0, 4.6, 7.0)      # the built-in tram's sections, back to front (cabs at the ends)


def tram_sections():
    """[(centre along the tram, length)] of the built-in tram's sections, and the gap (bellows) between."""
    L = TRAM_TYPE[1]
    gap = (L - sum(TRAM_SECTIONS)) / (len(TRAM_SECTIONS) - 1)
    out, x = [], -L / 2
    for sl in TRAM_SECTIONS:
        out.append((x + sl / 2, sl))
        x += sl + gap
    return out, gap


def _tram_section_bm(i):
    """One section of the built-in tram, centred on its own origin."""
    secs, gap = tram_sections()
    cx, sl = secs[i]
    n = len(secs)
    L, W, H = TRAM_TYPE[1], TRAM_TYPE[2], TRAM_TYPE[3]
    bm = bmesh.new()
    X, Y, Z = Vector((1, 0, 0)), Vector((0, 1, 0)), Vector((0, 0, 1))
    ax = (X, Y, Z)
    _box(bm, Vector((0, 0, (0.3 + 0.95) / 2)), ax, (sl, W, 0.65), 0)                 # skirt
    _box(bm, Vector((0, 0, (2.45 + H - 0.1) / 2)), ax, (sl, W, H - 0.1 - 2.45), 0)   # roof band
    _box(bm, Vector((0, 0, (0.95 + 2.45) / 2)), ax, (sl - 0.06, W - 0.04, 1.5), 1)   # windows
    for px in [-sl / 2 + 0.1, sl / 2 - 0.1] + ([0.0] if sl > 5 else []):              # pillars
        _box(bm, Vector((px, 0, 1.7)), ax, (0.16, W + 0.01, 1.5), 0)
    for sg in (1, -1):                                                                 # doors
        _box(bm, Vector((0, sg * (W / 2 + 0.005), 1.35)), ax, (1.3, 0.01, 2.0), 1)
        _box(bm, Vector((0, sg * (W / 2 + 0.008), 1.35)), ax, (0.05, 0.01, 2.0), 0)
    hb = gap / 2 + 0.01                                                                # half a bellows each end
    if i > 0:
        _box(bm, Vector((-sl / 2 - hb / 2, 0, 1.75)), ax, (hb, W - 0.3, 2.9), 6)
    if i < n - 1:
        _box(bm, Vector((sl / 2 + hb / 2, 0, 1.75)), ax, (hb, W - 0.3, 2.9), 6)
    if i == n // 2:                                                                    # pantograph, up on the wire
        _box(bm, Vector((0, 0, H + 0.05)), ax, (2.2, 1.6, 0.1), 6)
        top = WIRE_Z - 0.04
        knee = Vector((0.15, 0, H + (top - H) * 0.55))
        for sg in (1, -1):
            _tube(bm, [Vector((-0.95, sg * 0.55, H + 0.12)), knee + Y * sg * 0.3], 0.07, 6)   # lower arm
            _tube(bm, [knee + Y * sg * 0.3, Vector((-0.35, sg * 0.25, top - 0.06))], 0.05, 6)  # upper arm
        _box(bm, Vector((-0.35, 0, top - 0.03)), ax, (0.3, 1.7, 0.05), 6)                 # the head on the wire
    wheels = []
    for e in (1, -1):                                                                  # cab ends
        if (e > 0 and i == n - 1) or (e < 0 and i == 0):
            _box(bm, Vector((e * (sl / 2 + 0.01), 0, 1.65)), ax, (0.04, W - 0.3, 1.5), 1)  # windscreen
            for sg in (1, -1):
                _box(bm, Vector((e * (sl / 2 + 0.01), sg * (W / 2 - 0.3), 0.55)), ax, (0.03, 0.25, 0.12),
                     2 if e > 0 else 3)
            wheels += [e * (sl / 2 - 1.8), e * (sl / 2 - 5.2)]
    if i == n // 2:
        wheels += [-1.0, 1.0]
    for wx in wheels:                                                                  # bogies
        for sg in (1, -1):
            m = Matrix.Translation(Vector((wx, sg * (W / 2 - 0.45), 0.34))) @ Matrix.Rotation(math.pi / 2, 4, 'X')
            res = bmesh.ops.create_cone(bm, cap_ends=True, segments=16, radius1=0.34, radius2=0.34, depth=0.2, matrix=m)
            for f in {f for v in res["verts"] for f in v.link_faces}:
                f.material_index = 6
    return bm


def tram_section_meshes():
    """The built-in tram's sections as meshes (back to front), for a tram that bends at its joints."""
    out = []
    for i in range(len(TRAM_SECTIONS)):
        name = "Traffic Tram Section %d" % (i + 1)
        me = bpy.data.meshes.get(name)
        if me is None:
            bm = _tram_section_bm(i)
            me = bpy.data.meshes.new(name)
            bm.to_mesh(me)
            bm.free()
            for m in car_materials():
                me.materials.append(m)
        out.append(me)
    return out


def _tram_standin():
    """A plain 30 m low-floor tram: five sections with bellows, a band of windows, cab ends, a
    pantograph on the middle section (in one piece: see tram_section_meshes for one that bends)."""
    name = "Traffic Tram"
    me = bpy.data.meshes.get(name)
    if me is not None:
        return me
    bm = bmesh.new()
    secs = tram_section_meshes()
    for (cx, sl), sme in zip(tram_sections()[0], secs):
        tmp = sme.copy()
        tmp.transform(Matrix.Translation((cx, 0.0, 0.0)))
        bm.from_mesh(tmp)
        bpy.data.meshes.remove(tmp)
    me = bpy.data.meshes.new(name)
    bm.to_mesh(me)
    bm.free()
    for m in car_materials():
        me.materials.append(m)
    return me


def _model_joints(me):
    """Where a tram model bends: its joints (bellows) are narrower than the bodies either side, or at
    least much more detailed (folds), so they show as dips in its width along its length that are
    deep, or slight but busy with vertices. [x] of each joint's middle, back to front."""
    L = me.get("L", 0.0)
    if L < 12.0:
        return []
    step = 0.25
    n = int(L / step) + 1
    wid, cnt = [0.0] * n, [0] * n
    for v in me.vertices:
        if 0.9 < v.co.z < 2.6:                           # the body's sides, below the roof and above the wheels
            i = min(n - 1, max(0, int((v.co.x + L / 2) / step)))
            wid[i] = max(wid[i], abs(v.co.y))
            cnt[i] += 1
    have = [i for i in range(n) if cnt[i]]
    if len(have) < 10:
        return []
    full = sorted(wid[i] for i in have)[int(len(have) * 0.7)]
    busy = 2.5 * sorted(cnt[i] for i in have)[len(have) // 2]
    dips = [i for i in have if wid[i] < full - 0.01 and 3.0 < i * step < L - 3.0]
    runs = []
    for i in dips:                                       # dips a bin or two apart are one
        if runs and i - runs[-1][-1] <= 2:
            runs[-1].append(i)
        else:
            runs.append([i])
    joints = []
    for run in runs:
        deep = min(wid[i] for i in run) < full - 0.07
        dense = sum(cnt[i] for i in run) / len(run) >= busy
        if (deep or dense) and (run[-1] - run[0] + 1) * step <= 2.0:
            x = -L / 2 + (run[0] + run[-1] + 1) / 2 * step
            if not joints or x - joints[-1] > 3.0:
                joints.append(x)
    return joints


def tram_layout(scene):
    """The tram that bends: ([(centre along it, length)] of its sections, back to front, [mesh]), for
    the built-in tram or a model of the user's cut at its joints; None: one rigid piece."""
    whole = tram_mesh(scene)
    if whole.name == "Traffic Tram":
        return tram_sections()[0], tram_section_meshes()
    if not scene.traffic_tram_bend:
        return None
    key = "%s|%d" % (whole.get("src", ""), int(bool(whole.get("flip"))))
    if whole.get("cut_key") != key:
        cuts = _model_joints(whole)
        whole["cut_key"], whole["joints"] = key, cuts
    cuts = list(whole.get("joints", []))
    if not cuts:
        return None
    L = whole["L"]
    edges = [-L / 2 - 0.01] + cuts + [L / 2 + 0.01]
    secs = [((a + b) / 2, b - a) for a, b in zip(edges, edges[1:])]
    meshes = []
    for i, (cx, sl) in enumerate(secs):
        name = "Traffic Tram Model Section %d" % (i + 1)
        me = bpy.data.meshes.get(name)
        if me is None or me.get("cut_key") != key or len(me.vertices) == 0:
            bm = bmesh.new()
            bm.from_mesh(whole)
            for x, keep_side in ((edges[i], 1), (edges[i + 1], -1)):
                if -L / 2 < x < L / 2:
                    geom = bm.verts[:] + bm.edges[:] + bm.faces[:]
                    bmesh.ops.bisect_plane(bm, geom=geom, plane_co=(x, 0, 0), plane_no=(1, 0, 0))
            bm.faces.ensure_lookup_table()
            gone = [f for f in bm.faces if not (edges[i] - 1e-4 <= f.calc_center_median().x <= edges[i + 1] + 1e-4)]
            bmesh.ops.delete(bm, geom=gone, context='FACES')
            bmesh.ops.translate(bm, vec=(-cx, 0, 0), verts=bm.verts)
            if me is None:
                me = bpy.data.meshes.new(name)
            me.materials.clear()                         # (before the faces: clearing slots resets their indices)
            for m in whole.materials:
                me.materials.append(m)
            bm.to_mesh(me)
            bm.free()
            me["cut_key"] = key
        meshes.append(me)
    return secs, meshes


def tram_section_frames(frames, secs=None):
    """A tram bending at its joints: for each section (back to front) its frames, (frame, x, y, z, yaw,
    ...) as the tram's own, with each section where the track was that far ahead of (behind) the
    tram's middle, turned along the chord between its ends."""
    pts = [Vector((f[1], f[2], f[3])) for f in frames]
    D = [0.0]
    for a, b in zip(pts, pts[1:]):
        D.append(D[-1] + (b - a).xy.length)
    y0, y1 = frames[0][4], frames[-1][4]
    d0, d1 = Vector((math.cos(y0), math.sin(y0), 0.0)), Vector((math.cos(y1), math.sin(y1), 0.0))

    def at(dist):
        if dist <= 0.0:
            return pts[0] + d0 * dist
        if dist >= D[-1]:
            return pts[-1] + d1 * (dist - D[-1])
        k = max(0, bisect.bisect_right(D, dist) - 1)
        while k + 1 < len(D) and D[k + 1] - D[k] < 1e-9:
            k += 1
        seg = D[k + 1] - D[k] if k + 1 < len(D) else 0.0
        return pts[k] if seg <= 0.0 else pts[k].lerp(pts[k + 1], (dist - D[k]) / seg)
    out = []
    for cx, sl in (secs or tram_sections()[0]):
        h = sl * 0.4
        fs = []
        for f, dd in zip(frames, D):
            a, b = at(dd + cx + h), at(dd + cx - h)
            c = (a + b) / 2
            ch = (a - b).xy
            yaw = f[4]
            if ch.length > 1e-6:
                yaw = f[4] + (math.atan2(ch.y, ch.x) - f[4] + math.pi) % (2 * math.pi) - math.pi
            fs.append((f[0], c.x, c.y, f[3], yaw) + tuple(f[5:]))
        out.append(fs)
    return out


def build_tram_rails(tracks):
    """Grooved rails set into the road along every tram lane and its straight-on paths through junctions."""
    keep = set()
    per_road = {}
    for t in tracks:
        if t.kind == "lane" and t.tram:
            per_road.setdefault(t.road.name, []).append((t, 0.0, t.length))
            for u in t.turns:
                u = tracks[u] if isinstance(u, int) else u
                if u.turn == 'S':
                    per_road.setdefault(t.road.name, []).append((u, 0.0, u.length))
    rail = _material("Traffic Rail", (0.62, 0.6, 0.58), 0.22, metal=1.0)     # polished by the wheels
    groove = _material("Traffic Rail Groove", (0.01, 0.01, 0.01), 0.9)
    Z = Vector((0, 0, 1))
    for road, runs in per_road.items():
        bm = bmesh.new()
        for t, s0, s1 in runs:
            n_s = max(2, int((s1 - s0) / 1.5) + 1)
            for side in (1, -1):
                for o, w, m in ((TRAM_GAUGE / 2 + 0.03, 0.07, 0), (TRAM_GAUGE / 2 - 0.02, 0.035, 1)):
                    prev = None
                    for i in range(n_s):
                        s = s0 + (s1 - s0) * i / (n_s - 1)
                        p, d = t.pos(s)
                        left = Z.cross(d).normalized()
                        c = p + left * side * o + Z * (0.005 if m == 0 else 0.0055)
                        row = (bm.verts.new(c - left * w / 2), bm.verts.new(c + left * w / 2))
                        if prev is not None:
                            f = bm.faces.new((prev[0], row[0], row[1], prev[1]))
                            f.material_index = m
                        prev = row
        me = bpy.data.meshes.new(road + " Tram Rails")
        bm.to_mesh(me)
        bm.free()
        me.materials.append(rail)
        me.materials.append(groove)
        _own_object(road, "Tram Rails", me, road + " Tram Rails")
        keep.add((road, "Tram Rails"))
    return keep


def build_bike_crossings(juncs, tracks):
    """Red bike crossings: the bikes' straight-on ways through a junction painted red, with white blocks
    along both edges (none where two crossings lie over each other)."""
    keep = set()
    Z = Vector((0, 0, 1))
    block, gap, wide = 0.5, 0.5, 0.3
    for J in juncs:
        if J.ring or not J.jp.bike_cross:
            continue
        ways = [(t, t.src.road.traffic_road.bike_width / 2, t.exit.road.traffic_road.bike_width / 2)
                for t in tracks if t.kind == "turn" and t.bike and t.turn == 'S' and t.junction is J]
        if not ways:
            continue
        bm = bmesh.new()

        def ribbon(t, s0, s1, edge0, edge1, lift, mat):
            """A strip of way t between two offsets from its middle (functions of s)."""
            n = max(1, int(math.ceil((s1 - s0) / 0.5)))
            prev = None
            for i in range(n + 1):
                s = s0 + (s1 - s0) * i / n
                p, d = t.pos(s)
                left = Z.cross(d).normalized()
                p = Vector((p.x, p.y, J.at.z + lift))
                row = (bm.verts.new(p + left * edge0(s)), bm.verts.new(p + left * edge1(s)))
                if prev is not None:
                    bm.faces.new((prev[0], row[0], row[1], prev[1])).material_index = mat
                prev = row

        def on_another(t, p):
            for u, a, b in ways:
                if u is not t and any((p - q).xy.length < max(a, b) + 0.15 for q in u_pts[id(u)]):
                    return True
            return False
        u_pts = {id(t): [t.pos(t.length * i / 200.0)[0] for i in range(201)] for t, _, _ in ways}
        for k, (t, a, b) in enumerate(ways):
            def half(s, a=a, b=b, L=t.length):
                return a + (b - a) * s / L
            # (each a hair above the last, so two crossings never lie in one plane)
            ribbon(t, 0.0, t.length, lambda s: -half(s), half, 0.0025 + 0.0002 * min(k, 7), 0)
            m = max(1, int((t.length + gap) / (block + gap)))
            s = (t.length - m * block - (m - 1) * gap) / 2
            for _ in range(m):
                mid, d = t.pos(s + block / 2)
                left = Z.cross(d).normalized()
                for sg in (1, -1):
                    if not on_another(t, mid + left * sg * (half(s) - wide / 2)):
                        ribbon(t, s, s + block, lambda x: sg * half(x) - (wide if sg > 0 else 0.0),
                               lambda x: sg * half(x) + (0.0 if sg > 0 else wide), 0.0045, 1)
                s += block + gap
        me = bpy.data.meshes.new(J.ob.name + " Bike Crossings")
        bm.to_mesh(me)
        bm.free()
        mats = road_materials()
        me.materials.append(mats[4])
        me.materials.append(mats[3])
        _own_object(J.ob.name, "Bike Crossings", me, J.ob.name + " Bike Crossings")
        keep.add((J.ob.name, "Bike Crossings"))
    return keep


WIRE_Z = 5.8          # the contact wire above the rails
WIRE_SPAN = 30.0      # between the poles
WIRE_ZIG = 0.2        # the wire zigzags this far either side, so it wears the pantograph evenly


def _wire_off(t, s):
    """Where the contact wire is, to the left of a tram lane's centre, at s along it: furthest out at
    each pole (a pole every WIRE_SPAN along the road), the other way at the next."""
    sr = t.a + s if t.d > 0 else t.b - s
    g = (sr / (2 * WIRE_SPAN)) % 1.0
    tri = 1.0 - 4.0 * g if g < 0.5 else 4.0 * g - 3.0
    return WIRE_ZIG * tri * t.d


def _tube(bm, pts, w, mat):
    """A thin square tube along pts."""
    Z = Vector((0, 0, 1))
    rings = []
    for i, p in enumerate(pts):
        a, b = pts[max(0, i - 1)], pts[min(len(pts) - 1, i + 1)]
        d = (b - a)
        d = d.normalized() if d.length > 1e-9 else Vector((1, 0, 0))
        side = d.cross(Z)
        side = side.normalized() if side.length > 1e-6 else Vector((1, 0, 0))
        up = side.cross(d).normalized()
        rings.append([bm.verts.new(p + (side * x + up * y) * (w / 2)) for x, y in ((1, 1), (-1, 1), (-1, -1), (1, -1))])
    for r0, r1 in zip(rings, rings[1:]):
        for k in range(4):
            f = bm.faces.new((r0[k], r1[k], r1[(k + 1) % 4], r0[(k + 1) % 4]))
            f.material_index = mat


def build_tram_wires(tracks):
    """Overhead line: a contact wire over every tram track (zigzagging between the poles, and on through
    the junctions), and poles beside the tracks with arms out over them."""
    keep = set()
    Z = Vector((0, 0, 1))
    pole_m = _material("Traffic Wire Pole", (0.16, 0.18, 0.17), 0.45, metal=0.6)
    wire_m = _material("Traffic Contact Wire", (0.22, 0.14, 0.09), 0.35, metal=1.0)
    per_road = {}
    for t in tracks:
        if t.kind == "lane" and t.tram and t.road.traffic_road.tram_wires:
            per_road.setdefault(t.road.name, []).append(t)
    for road, lanes in per_road.items():
        r = lanes[0].road.traffic_road
        bm = bmesh.new()
        crossings = [cr.s for cr in road_crossings(r)]
        for t in lanes:
            # the wire along the lane
            n_s = max(2, int(t.length / 1.5) + 1)
            pts = []
            for i in range(n_s):
                s = t.length * i / (n_s - 1)
                p, d = t.pos(s)
                pts.append(p + Z.cross(d).normalized() * _wire_off(t, s) + Z * WIRE_Z)
            _tube(bm, pts, 0.025, 1)
            # and on through the junction, from where it is at the lane's end to where it is at the next
            for u in t.turns:
                u = tracks[u] if isinstance(u, int) else u
                if u.turn != 'S':
                    continue
                w0 = _wire_off(t, t.length)
                ex = tracks[u.exit] if isinstance(u.exit, int) else u.exit
                w1 = _wire_off(ex, 0.0) if ex is not None and ex.kind == "lane" else w0
                n_u = max(2, int(u.length / 1.0) + 1)
                pts = []
                for i in range(n_u):
                    f = i / (n_u - 1)
                    p, d = u.pos(u.length * f)
                    pts.append(p + Z.cross(d).normalized() * (w0 + (w1 - w0) * f) + Z * WIRE_Z)
                _tube(bm, pts, 0.025, 1)
            # poles beside the track, out from the street's middle, each with its arms out over the wire
            side = 1.0 if t.off >= 0.0 else -1.0
            reach = (TRAM_BED - TRAM_SEP / 2 + 0.4) if tram_middle(r) else (r.lane_width / 2 + bike_room(r) + 0.7)
            sr = math.ceil((t.a + 8.0) / WIRE_SPAN) * WIRE_SPAN
            while sr < t.b - 8.0:
                if all(abs(sr - c) > 5.0 for c in crossings):
                    p, tan, n = t.line.at(sr)
                    s = sr - t.a if t.d > 0 else t.b - sr
                    over = p + n * t.off
                    left = n * t.d                       # the lane's left
                    wire = over + left * _wire_off(t, s) + Z * WIRE_Z
                    base = p + n * (t.off + side * reach)
                    out = n * side
                    _box(bm, base + Z * 3.3, (tan, n, Z), (0.22, 0.22, 6.6), 0)
                    tip = over - out * 0.6
                    a0, a1 = base + Z * 6.35, tip + Z * 6.35
                    _box(bm, (a0 + a1) / 2, (out, tan, Z), ((a1 - a0).length, 0.07, 0.07), 0)      # the arm
                    _tube(bm, [base + Z * 5.75, wire.copy()], 0.04, 0)                              # the registration arm
                    _tube(bm, [Vector((wire.x, wire.y, a0.z)), wire.copy()], 0.015, 1)           # the hanger
                sr += WIRE_SPAN
        me = bpy.data.meshes.new(road + " Tram Wires")
        bm.to_mesh(me)
        bm.free()
        me.materials.append(pole_m)
        me.materials.append(wire_m)
        _own_object(road, "Tram Wires", me, road + " Tram Wires")
        keep.add((road, "Tram Wires"))
    return keep


def tram_ring_crossings(J, tracks):
    """Where trams cut across a roundabout's ring (crossing the island): [point], one for both tracks."""
    if not J.ring or J.jp.tram_way == 'ROUND':
        return []
    C = J.at
    pts = []
    for u in tracks:
        if u.kind != "turn" or not u.tram or u.junction is not J:
            continue
        rs = [((p - C).xy.length, p) for p in u.pts]
        for (r0, p0), (r1, p1) in zip(rs, rs[1:]):
            if (r0 - J.rc) * (r1 - J.rc) <= 0.0 and r0 != r1:
                f = (J.rc - r0) / (r1 - r0)
                pts.append(p0.lerp(p1, f))
    out = []
    for p in pts:
        for i, (q, n) in enumerate(out):
            if (p - q).length < 6.0:
                out[i] = ((q * n + p) / (n + 1), n + 1)
                break
        else:
            out.append((p, 1))
    return [q for q, n in out]


def build_tram_warnings(scene, tracks, juncs, cars):
    """Two red lamps flashing in turn on the island, facing the ring's traffic before each place the
    trams cross it, while a tram comes up to it or is on it: the cars on the ring stop."""
    Z = Vector((0, 0, 1))
    fps = scene.render.fps / scene.render.fps_base
    trams = [c for c in cars if c.kind == "tram"]
    for J in juncs:
        if not J.ring or not J.jp.tram_lights:
            continue
        for k, P in enumerate(tram_ring_crossings(J, tracks)):
            C = J.at
            rv = (P - C).xy.to_3d()
            ang = math.atan2(rv.y, rv.x)
            arc = TRAM_BED + 4.0                          # back along the ring, past the tram's way
            a2 = ang - J.dir * arc / max(1.0, J.Ri)
            rad = J.Ri - 0.45
            Q = Vector((C.x + math.cos(a2) * rad, C.y + math.sin(a2) * rad, C.z + 0.12))
            tan = Vector((-math.sin(a2), math.cos(a2), 0.0)) * J.dir   # the way the ring's traffic goes
            face, side = -tan, (-tan).cross(Z)
            bm = bmesh.new()
            _box(bm, Q + Z * 1.4, (face, side, Z), (0.1, 0.1, 2.8), 0)
            head = Q + Z * 2.45 + face * 0.08
            _box(bm, head, (face, side, Z), (0.08, 0.8, 0.36), 1)
            for sg, mat in ((1, 2), (-1, 5)):
                _quad(bm, head + face * 0.042 + side * (sg * 0.2), side, Z, 0.22, 0.22, mat)
            # when: a tram up to it (nose within 6 s, or 4 m) or on it
            busy = set()
            for c in trams:
                fr = c.frames
                for a, b in zip(fr, fr[1:]):
                    d0 = math.dist(a[1:3], P.xy)
                    d1 = math.dist(b[1:3], P.xy)
                    v = abs(d0 - d1) * fps
                    if d1 < c.L / 2 + 4.0 or (d1 < d0 and d1 - c.L / 2 < 4.0 + v * 6.0):
                        busy.add(int(b[0]))
            f0 = scene.frame_start

            def state(t, busy=busy, f0=f0):
                f = f0 + int(round(t * fps))
                if f not in busy:
                    return "-", "-"
                return ("R", "-") if int(t * 2.4) % 2 == 0 else ("-", "R")
            tag = "%s tram %d" % (J.ob.name, k)
            _signal_object(tag, "Tram Lights", bm, state, scene)


def _stop_parts(curve, line):
    """The parts of the detailed stops of a street: shelters, signs, paving, benches, bins, railings."""
    r = curve.traffic_road
    mid = tram_middle(r)
    half, pw = half_width(r), r.pavement
    Z = Vector((0, 0, 1))
    side = 1.0 if r.drive == 'LEFT' else -1.0
    parts = []

    def put(kind, args, p, back):
        """Stand a part at p with its back (+Y) towards `back`."""
        parts.append((kind, args, p, back.cross(Z)))
    stops = (([(st, 0) for st in r.bus_stops] if r.bus else []) +
             ([(st, 1) for st in r.tram_stops] if r.tram and not mid else [])) if pw >= 1.2 else []
    for st, tram in stops:
        if not (0.0 < st.s < line.length):
            continue
        p, t, n = line.at(st.s)
        for sg in (1, -1):
            out = n * sg
            up = Z * r.kerb
            depth = max(0.6, min(1.5, pw - 1.0))
            at = p + out * (half + pw - 0.12 - depth / 2) + up
            put("shelter", (4.4, depth, tram, 1 if depth > 1.0 else 0), at, out)
            d = 1 if sg < 0 else -1                        # towards the front of the bus
            q = p + t * (6.0 * d)
            put("stop", (tram, 0, 0, 0), q + out * (half + 0.45) + up, out)
            put("bin", (0, 0, 0, 0), p + t * (3.1 * d) + out * (half + pw - 0.45) + up, out)
            put("tactile", (12.0, 0, 0, 0), p + out * (half + 0.42) + up, out)
    if mid:
        w, L = r.tram_platform, tram_type(_scene())[1]
        for st in r.tram_stops:
            if not (0.0 < st.s < line.length):
                continue
            p, t, n = line.at(st.s)
            for sg in (1, -1):
                out = n * sg
                d = sg * side                              # the way the trams on this side go
                up = Z * 0.26
                depth = max(0.6, min(1.5, w - 1.0))
                back = TRAM_BED + w - 0.16
                Ls = min(8.6, L * 0.4)
                put("shelter", (Ls, depth, 1, 1 if depth > 1.0 else 0), p + out * (back - 0.06 - depth / 2) + up, out)
                put("stop", (1, 0, 0, 0), p + t * (d * (L / 2 - 2.0)) + out * (TRAM_BED + 0.62) + up, out)
                put("tactile", (L, 0, 0, 0), p + out * (TRAM_BED + 0.38) + up, out)
                put("tickets", (0, 0, 0, 0), p + t * (d * (Ls / 2 + 0.75)) + out * (back - 0.24) + up, out)
                put("bin", (0, 0, 0, 0), p - t * (d * (Ls / 2 + 0.6)) + out * (back - 0.28) + up, out)
                a, b = Ls / 2 + 1.3, L / 2 - 0.5
                if b - a > 1.0:
                    for e in (1, -1):
                        put("railing", (b - a, 0, 0, 0), p + t * (e * (a + b) / 2) + out * back + up, out)
    return parts


def build_street_lamps(scene, roads, cuts):
    """Street lamps along the streets that want them, burning with the scene's Night Lights."""
    keep = set()
    Z = Vector((0, 0, 1))
    for curve, line in roads:
        r = curve.traffic_road
        if not r.lamps:
            continue
        half = half_width(r)
        reach = min(4.0, max(1.6, 0.35 * half + 0.5))
        busy = [st.s for st in r.bus_stops] if r.bus else []
        busy += [st.s for st in r.tram_stops] if r.tram else []
        zebras = [cr.s for cr in road_crossings(r)]
        parts, lights = [], []
        for a, b, _ea, _eb in pieces_of(line, cuts[curve.name]):
            a, b = a + 7.0, b - 7.0
            if b < a:
                continue
            n = max(1, int(round((b - a) / r.lamp_spacing)))
            for sg in (1, -1):
                at = [a + (b - a) * (i + (0.5 if sg < 0 and n > 1 else 0.0)) / n for i in range(n + 1)]
                if b - a < 0.5 * r.lamp_spacing:
                    at = [(a + b) / 2]                     # a short piece between two junctions: one

                def free(s):
                    return (a - 0.1 <= s <= b + 0.1 and not any(abs(s - q) < 8.5 for q in busy) and
                            not any(abs(s - q) < 3.2 for q in zebras))
                put = [s for s in at if free(s)]
                # A lamp in the way of a stop moves to the stop's nearest end, where there is room for it.
                for s in at:
                    if any(abs(s - q) < 8.5 for q in busy):
                        ends = sorted((q + e * 8.6 for q in busy for e in (1, -1)), key=lambda v: abs(v - s))
                        put += [v for v in ends if abs(v - s) < 17.2 and free(v) and
                                all(abs(v - o) >= 0.5 * r.lamp_spacing for o in put)][:1]
                for s in sorted(put):
                    p, t, nl = line.at(s)
                    out = nl * sg
                    q = p + out * (half + 0.55) + Z * (r.kerb if r.pavement > 0 else 0.0)
                    parts.append(("lamp", (r.lamp_height, reach, 0, 0), q, (-out).cross(Z)))
                    lights.append(q - out * (reach + 0.3) + Z * (r.lamp_height - 0.05))
        if not parts:
            continue
        tag = curve.name
        _own_object(tag, "Street Lamps", street_mesh(tag + " Street Lamps", parts, lamp_materials()),
                    tag + " Street Lamps")
        keep.add((tag, "Street Lamps"))
        la = night_light("Traffic Street Lamp", 'SPOT', 1400.0, (1.0, 0.78, 0.52), spot_size=2.45,
                         spot_blend=0.7, shadow_soft_size=0.12)
        for i, q in enumerate(lights):
            ob = _own_object(tag, "Lamp %d" % i, la, "%s Lamp %d" % (tag, i))
            ob.location = q
            keep.add((tag, "Lamp %d" % i))
    return keep


def build_bus_stops(scene, roads):
    """A shelter and a stop sign on the pavement at each bus stop, on both sides of the road."""
    keep = set()
    if detailed(scene):
        for curve, line in roads:
            parts = _stop_parts(curve, line)
            if parts:
                ob = _own_object(curve.name, "Bus Stops", street_mesh(curve.name + " Bus Stops", parts, stop_materials()),
                                 curve.name + " Bus Stops")
                ob["letters"] = 1.0
                keep.add((curve.name, "Bus Stops"))
        return keep
    Z = Vector((0, 0, 1))
    frame = _material("Traffic Shelter Frame", (0.12, 0.13, 0.14), 0.4, metal=0.6)
    glass = bpy.data.materials.get("Traffic Shelter Glass")
    if glass is None:
        glass = _material("Traffic Shelter Glass", (0.8, 0.85, 0.85), 0.05)
        b = glass.node_tree.nodes.get("Principled BSDF")
        if b is not None and "Transmission Weight" in b.inputs:
            b.inputs["Transmission Weight"].default_value = 0.9
    sign = _material("Traffic Stop Sign", (0.85, 0.6, 0.02), 0.4)
    tram_sign = _material("Traffic Tram Stop Sign", (0.05, 0.25, 0.6), 0.4)
    def shelter(bm, c, t, out, depth, q, sign_mat):
        """A shelter at c (on the ground), its back towards out; the stop sign at q."""
        ax = (t, out, Z)
        Ls = 4.0
        for x in (-Ls / 2, Ls / 2):                      # posts and side glass
            for y in (-depth / 2, depth / 2):
                _box(bm, c + t * x + out * y + Z * 1.2, ax, (0.07, 0.07, 2.4), 0)
            _box(bm, c + t * x + Z * 1.25, ax, (0.02, depth - 0.1, 1.9), 1)
        _box(bm, c + out * (depth / 2) + Z * 1.25, ax, (Ls - 0.1, 0.02, 1.9), 1)      # back
        _box(bm, c + Z * 2.45, ax, (Ls + 0.3, depth + 0.3, 0.1), 0)                   # roof
        _box(bm, c + out * (depth / 2 - 0.25) + Z * 0.45, ax, (Ls * 0.6, 0.35, 0.06), 0)  # bench
        _box(bm, q + Z * 1.4, ax, (0.07, 0.07, 2.8), 0)
        _box(bm, q + Z * 2.6, ax, (0.03, 0.45, 0.45), sign_mat)

    for curve, line in roads:
        r = curve.traffic_road
        mid = tram_middle(r)
        stops = (([(st, 2) for st in r.bus_stops] if r.bus else []) +
                 ([(st, 3) for st in r.tram_stops] if r.tram and not mid else []))
        if r.pavement < 1.2:
            stops = []
        plat = [st for st in r.tram_stops] if mid else []
        if not stops and not plat:
            continue
        bm = bmesh.new()
        half, pw, kb = half_width(r), r.pavement, r.kerb
        for st, sign_mat in stops:
            if not (0.0 < st.s < line.length):
                continue
            p, t, n = line.at(st.s)
            for sg in (1, -1):
                out = n * sg                                   # away from the road
                depth = min(1.4, pw - 0.6)
                c = p + out * (half + pw - 0.15 - depth / 2) + Z * kb
                # the stop sign at the kerb, where the bus front stops
                q = p + t * (6.0 * (1 if sg < 0 else -1)) + out * (half + 0.5) + Z * kb
                shelter(bm, c, t, out, depth, q, sign_mat)
        # Trams in the middle: a shelter on each platform, its back to the cars.
        side = 1.0 if r.drive == 'LEFT' else -1.0
        pwid = r.tram_platform
        for st in plat:
            if not (0.0 < st.s < line.length):
                continue
            p, t, n = line.at(st.s)
            for sg in (1, -1):
                out = n * sg
                d = sg * side                                  # the way the trams on this side go
                depth = min(1.4, pwid - 0.9)
                c = p + out * (TRAM_BED + pwid - 0.25 - depth / 2) + Z * 0.26
                q = p + t * (d * (TRAM_TYPE[1] / 2 - 2.0)) + out * (TRAM_BED + 0.45) + Z * 0.26
                shelter(bm, c, t, out, depth, q, 3)
        me = bpy.data.meshes.new(curve.name + " Bus Stops")
        bm.to_mesh(me)
        bm.free()
        for m in (frame, glass, sign, tram_sign):
            me.materials.append(m)
        _own_object(curve.name, "Bus Stops", me, curve.name + " Bus Stops")
        keep.add((curve.name, "Bus Stops"))
    return keep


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
        mw = curve.matrix_world
        pts = [mw @ co for co in self._centre(curve)]
        sp = curve.data.splines[0] if curve.data.splines else None
        self.cyclic = bool(sp and sp.use_cyclic_u)
        if len(pts) < 2 or sum((b - a).length for a, b in zip(pts, pts[1:])) < STEP:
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

    @staticmethod
    def _centre(curve):
        """The points along the curve's first spline (in the curve's own space)."""
        cd = curve.data
        tmp = None
        if cd.bevel_depth or cd.extrude or cd.bevel_object or cd.taper_object:
            # A curve with a thickness is a surface: its centre is the same curve without it.
            cd = cd.copy()
            cd.bevel_depth = cd.extrude = 0.0
            cd.bevel_object = cd.taper_object = None
            tmp = bpy.data.objects.new("Traffic Line", cd)
            ob = tmp
        else:
            ob = curve.evaluated_get(bpy.context.evaluated_depsgraph_get())
        me = ob.to_mesh()
        pts = [v.co.copy() for v in me.vertices]
        if len(curve.data.splines) > 1:
            joined = {tuple(sorted(e.vertices)) for e in me.edges}
            n = next((i for i in range(1, len(pts)) if (i - 1, i) not in joined), len(pts))
            pts = pts[:n]
        ob.to_mesh_clear()
        if tmp is not None:
            bpy.data.objects.remove(tmp)
            bpy.data.curves.remove(cd)
        return pts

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

# The name of the scene to build (not the scene itself: undo and opening a file free it).
_PENDING = {"scene": ""}
# True while this module steps through the undo history itself.
_STEPPING = [False]


def _rebuild_later():
    sc = bpy.data.scenes.get(_PENDING["scene"])
    _PENDING["scene"] = ""
    if sc is None:
        return None
    try:
        rebuild_all(sc)
    except Exception as e:
        print("traffic:", e)
    sc.traffic_stale = False
    # The build happens after the undo step of the setting itself, so it needs a step of its own: undo
    # reuses the data it believes unchanged, and would mix the old and the new build (and crash).
    _undo_op("undo_push", message="Update Traffic")
    return None


def _undo_op(name, **kw):
    wm = bpy.context.window_manager
    if not wm or not wm.windows:
        return
    try:
        with bpy.context.temp_override(window=bpy.context.window or wm.windows[0]):
            op = getattr(bpy.ops.ed, name)
            if op.poll():
                op(**kw)
    except RuntimeError as e:
        print("traffic:", e)


def _step_again(name):
    _STEPPING[0] = True
    try:
        # Several settings changed quickly each have their step, and one build after them.
        for _i in range(64):
            if not any(s.traffic_stale for s in bpy.data.scenes):
                break
            before = _UNDO_COUNT[0]
            _undo_op(name)
            if before == _UNDO_COUNT[0]:            # nothing left to step through
                break
    finally:
        _STEPPING[0] = False
    return None


_UNDO_COUNT = [0]


def _after_undo_step(name):
    _UNDO_COUNT[0] += 1
    if bpy.app.timers.is_registered(_rebuild_later):      # what it was going to build was undone
        bpy.app.timers.unregister(_rebuild_later)
    _PENDING["scene"] = ""
    if _STEPPING[0] or bpy.app.background:
        return
    # A state between a setting and its build: go on to the one before (or after) it, so that one
    # undo takes back both.
    if any(s.traffic_stale for s in bpy.data.scenes):
        bpy.app.timers.register(functools.partial(_step_again, name), first_interval=0.0)


@bpy.app.handlers.persistent
def _after_undo(*_args):
    _after_undo_step("undo")


@bpy.app.handlers.persistent
def _after_redo(*_args):
    _after_undo_step("redo")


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
    # Opening a file drops the timer, so ask for the timer itself.
    if not bpy.app.timers.is_registered(_rebuild_later):
        bpy.app.timers.register(_rebuild_later, first_interval=0.4)
    _PENDING["scene"] = context.scene.name
    context.scene.traffic_stale = True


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


class TrafficBusStop(bpy.types.PropertyGroup):
    s: FloatProperty(name="Position", default=50.0, min=0.0, unit='LENGTH', update=_upd,
                     description="Where the stop is, along the road (a stop on each side)")
    dwell: FloatProperty(name="Stop For", default=BUS_DWELL, min=3.0, soft_max=90.0, unit='TIME_ABSOLUTE',
                         update=_upd, description="Seconds a bus stands at the stop")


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
    overhead: BoolProperty(name="Overhead Signals", default=False, update=_upd,
                           description="Traffic lights on an arm over the lanes, besides the ones at the kerb "
                                       "(with detailed street furniture)")
    lamps: BoolProperty(name="Street Lamps", default=False, update=_upd,
                        description="Lamps along both sides; Night Lights turns them on")
    lamp_spacing: FloatProperty(name="Spacing", default=28.0, min=8.0, max=80.0, unit='LENGTH', update=_upd,
                                description="From one street lamp to the next on the same side")
    lamp_height: FloatProperty(name="Height", default=8.0, min=3.5, max=14.0, unit='LENGTH', update=_upd,
                               description="Height of the street lamps")
    surface: BoolProperty(name="Road Surface", default=True, update=_upd,
                          description="Build asphalt and markings along the line (off: only the cars, on your own street)")
    people: FloatProperty(name="People", default=4.0, min=0.0, soft_max=40.0, update=_upd,
                          description="People walking on each pavement, per 100 m (they need walkers: Add People)")
    cross: FloatProperty(name="Crossing", default=0.5, min=0.0, max=1.0, subtype='FACTOR', update=_upd,
                         description="Share of people who cross at each crossing they pass")
    seed: IntProperty(name="Seed", default=0, update=_upd)
    crossings: CollectionProperty(type=TrafficCrossing)
    bus: BoolProperty(name="Bus Route", default=False, update=_upd,
                      description="Buses run along this street in its kerb lane, both ways, and call at its stops")
    buses: FloatProperty(name="Buses an Hour", default=8.0, min=0.0, max=120.0, update=_upd,
                         description="Buses each way entering at an open end, an hour")
    bus_stops: CollectionProperty(type=TrafficBusStop)
    tram: BoolProperty(name="Tram Line", default=False, update=_upd,
                       description="Trams run along this street on rails in its kerb lane, both ways, and call at its stops")
    trams: FloatProperty(name="Trams an Hour", default=6.0, min=0.0, max=60.0, update=_upd,
                         description="Trams each way entering at an open end, an hour")
    tram_stops: CollectionProperty(type=TrafficBusStop)
    tram_place: EnumProperty(name="Tram Track", update=_upd, default='MIDDLE', items=(
        ('MIDDLE', "Middle", "Both tracks in the middle of the street on a kerbed bed of their own, with "
                             "platforms beside them at the stops (the car lanes move out)"),
        ('KERB', "Kerb Lane", "The trams share the kerb lane with the cars")))
    tram_platform: FloatProperty(name="Platform Width", default=2.6, min=1.5, max=6.0, unit='LENGTH', update=_upd,
                                 description="The strip each side of the tram bed: a platform at the stops, "
                                             "grass between them")
    tram_zebras: BoolProperty(name="Zebras to Platforms", default=True, update=_upd,
                              description="A zebra across the street at the end of each stop's platforms")
    tram_wires: BoolProperty(name="Overhead Wires", default=True, update=_upd,
                             description="Poles beside the tracks and a contact wire over them")
    bike: EnumProperty(name="Cycle Lane", update=_upd, items=(
        ('NONE', "None", "No room for bikes of their own"),
        ('LANE', "Painted Lane", "A red lane at the kerb side of the carriageway, behind a white line"),
        ('PATH', "Separate Path", "A red path between the road and the pavement, kept apart from the cars "
                                  "by a kerbed strip")))
    bike_width: FloatProperty(name="Width", default=1.8, min=1.0, max=4.0, unit='LENGTH', update=_upd,
                              description="Width of the cycle lane or path on each side")
    bikes: FloatProperty(name="Bikes a Minute", default=3.0, min=0.0, max=30.0, update=_upd,
                         description="Bikes entering each cycle lane a minute at an open end")
    bike_strip: FloatProperty(name="Separator", default=0.8, min=0.3, max=4.0, unit='LENGTH', update=_upd,
                              description="Width of the kerbed strip between the cars and the cycle path")


class TrafficJunction(bpy.types.PropertyGroup):
    enabled: BoolProperty(default=False)
    kind: EnumProperty(name="Kind", update=_upd, items=(
        ('CROSSING', "Junction", "The roads meet at a crossing, with or without traffic lights"),
        ('ROUNDABOUT', "Roundabout", "One lane round a central island; cars entering give way to those on it")))
    radius: FloatProperty(name="Radius", default=14.0, min=9.0, max=40.0, unit='LENGTH', update=_upd,
                          description="Outer radius of the roundabout's carriageway (9 m: compact, 25 m: large)")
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
    tram_way: EnumProperty(name="Trams", update=_upd, default='ACROSS', items=(
        ('ACROSS', "Across the Island", "Trams go straight on through a gap in the island; the cars on the "
                                        "ring give way to them"),
        ('ROUND', "Round the Ring", "Trams go round the ring with the cars, giving way as they come in")))
    ring_bikes: EnumProperty(name="Bikes", update=_upd, default='MIXED', items=(
        ('MIXED', "With the Cars", "Bikes ride round the ring in the cars' lane"),
        ('LANE', "Cycle Lane Round", "A red cycle lane round the outside of the ring, along the kerb, "
                                     "a dashed line inside it; cars coming in and going out give way to the bikes")))
    bike_cross: BoolProperty(name="Red Bike Crossings", default=False, update=_upd,
                             description="Paint the bikes' way straight across the junction red, with white "
                                         "blocks along both edges, between the cycle lanes on either side")
    tram_lights: BoolProperty(name="Tram Warning Lights", default=True, update=_upd,
                              description="Two red lamps flashing in turn on the island, before each place the "
                                          "trams cross the ring, while a tram comes")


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
    m = median_half(r)
    for d in (1, -1):
        for k in range(r.lanes):
            out.append((d, k, d * side * (m + (k + 0.5) * r.lane_width)))
    return out


def tram_middle(r):
    """The street's trams run in the middle, on a bed of their own."""
    return r.tram and r.tram_place == 'MIDDLE' and not r.one_way


def median_half(r):
    """From the centre line to the first car lane: the tram bed and its platforms (0: none)."""
    return TRAM_BED + r.tram_platform if tram_middle(r) else 0.0


def tram_tracks_of(r):
    """[(direction, offset)] of the tram tracks in the middle of the street."""
    if not tram_middle(r):
        return []
    side = 1.0 if r.drive == 'LEFT' else -1.0
    return [(d, d * side * TRAM_SEP / 2) for d in (1, -1)]


def tram_platforms(r, line_length):
    """[(s0, s1)] of the platforms along the street (a tram's length at each tram stop)."""
    if not tram_middle(r):
        return []
    hl = TRAM_TYPE[1] / 2 + 1.0
    if _SPAN.get(r.id_data.name, (0.0, 0.0, False))[2]:
        return [(st.s - hl, st.s + hl) for st in tram_stops(r)]
    return [(max(0.0, st.s - hl), min(line_length, st.s + hl)) for st in tram_stops(r)]


def car_half(r):
    """From the centre line to the edge of the car lanes."""
    return median_half(r) + r.lanes * r.lane_width / (2.0 if r.one_way else 1.0)


def bike_room(r):
    """What a cycle lane or path adds on each side, beyond the car lanes (to the kerb)."""
    if r.bike == 'LANE':
        return r.bike_width
    if r.bike == 'PATH':
        return r.bike_width + r.bike_strip
    return 0.0


def bike_lanes_of(r):
    """[(direction, offset)] of the cycle lanes (or paths): one each side, riding with the cars next
    to them (on a one-way road both ride its way)."""
    if r.bike == 'NONE':
        return []
    o = car_half(r) + (r.bike_strip if r.bike == 'PATH' else 0.0) + r.bike_width / 2
    side = 1.0 if r.drive == 'LEFT' else -1.0
    if r.one_way:
        return [(1, o), (1, -o)]
    return [(1, side * o), (-1, -side * o)]


def half_width(r):
    """From the centre line to the kerb: car lanes and any cycle lane or path."""
    return car_half(r) + bike_room(r)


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
        # A roundabout: carriageway between the island (Ri) and Ro, cars circling on the lane centre
        # rc, anticlockwise (dir 1, driving on the right) or clockwise (-1).
        self.ring = self.jp.kind == 'ROUNDABOUT'
        self.signals = self.jp.signals and not self.ring
        self.Ro = self.Ri = self.rc = 0.0
        self.band = self.rb = 0.0
        self.dir = 1
        self.corners = []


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
        if J.ring:
            _ring_size(J, [c for c, _, _, _, _ in dirs])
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
        if J.ring:
            J.corners = _ring_corners(J)
        juncs.append(J)
    _SPAN.clear()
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
    for c, line in roads:
        cs = cuts[c.name]
        start = min(cs, key=lambda x: x[0])[1] if line.cyclic and cs else 0.0
        _SPAN[c.name] = (start, line.length, line.cyclic)
    # Roundabouts: a zebra on every arm, a car length out from the ring.
    _RING_X.clear()
    for J in juncs:
        if J.ring:
            for a in J.arms:
                _RING_X.setdefault(a["road"].name, []).append(a["s"] + a["side"] * (RING_ZEBRA + ZEBRA / 2))
    return roads, juncs, cuts


class _Zebra:
    """A zebra the street makes itself (on a roundabout's arm), like a crossing without lights."""
    signals = False
    green = walk = offset = 0.0

    def __init__(self, s):
        self.s = s


class _At:
    """A crossing or a stop of the road, with its position (`s`) as `along` gives it."""

    def __init__(self, src, s):
        self.s = s
        for k in ("signals", "green", "walk", "offset", "dwell"):
            if hasattr(src, k):
                setattr(self, k, getattr(src, k))


_SPAN = {}                      # road name -> (where its first stretch starts, its length, goes round)


def along(name, s):
    """A position along a road the way its stretches count it: the last stretch of a closed road goes
    on past where the curve starts. None: past the end of the road."""
    start, length, cyclic = _SPAN.get(name, (0.0, 1e18, False))
    if cyclic:
        return start + (s - start) % length
    return s if s <= length else None


def _placed(r, items):
    out = []
    for it in items:
        s = along(r.id_data.name, it.s)
        if s is not None:
            out.append(_At(it, s))
    return out


def bus_stops(r):
    return _placed(r, r.bus_stops)


def tram_stops(r):
    return _placed(r, r.tram_stops)


_RING_X = {}
RING_ZEBRA = 6.0                # roundabout zebras: this far out from where the arm meets the ring


def platform_zebras(r):
    """[s] of the zebras out to the tram platforms in the middle of the street: one just past the end
    of each stop's platforms, across the whole street."""
    if not tram_middle(r) or not r.tram_zebras:
        return []
    hl = TRAM_TYPE[1] / 2 + 1.0
    return [st.s + hl + ZEBRA / 2 + 0.3 for st in tram_stops(r)]


def road_crossings(r):
    """The road's crossings: those set on it, then the zebras its roundabouts and tram platforms add."""
    return _placed(r, list(r.crossings) + [_Zebra(s) for s in _RING_X.get(r.id_data.name, ())] +
                   [_Zebra(s) for s in platform_zebras(r)])


# ---------------------------------------------------------------- roundabouts

def _ring_size(J, curves):
    """A roundabout's carriageway (island Ri to Ro), the lane centre cars circle on, which way they
    go round, and how far out the arms start (past the ring, plus the corner)."""
    jp = J.jp
    lw = max(c.traffic_road.lane_width for c in curves)
    # A cycle lane round the outside (its width more, the island as it was), the cars inside it.
    bws = [c.traffic_road.bike_width for c in curves if c.traffic_road.bike != 'NONE']
    J.band = max(bws) if bws and jp.ring_bikes == 'LANE' else 0.0
    J.Ri = max(1.0, jp.radius - min(lw + 1.75, jp.radius - 1.0))
    J.rc = (jp.radius + J.Ri) / 2
    J.Ro = jp.radius + J.band
    J.rb = J.Ro - J.band / 2
    J.dir = -1 if curves[0].traffic_road.drive == 'LEFT' else 1
    edge = 0.0
    for c in curves:
        h = half_width(c.traffic_road)
        edge = max(edge, math.sqrt(max(0.0, J.Ro * J.Ro - h * h)))
    J.R = max(J.R, edge + jp.corner + 0.5)


def _ring_hit(k, u, c0, Ro):
    """Where the kerb line k + x u, going in towards the centre c0, first meets the circle Ro."""
    w = (k - c0).xy
    uu = u.xy
    b = w.dot(uu)
    disc = b * b - w.length_squared + Ro * Ro
    if disc < 0.0:
        return None
    x = -b + math.sqrt(disc)
    p = k + u * x
    p.z = c0.z
    return p


def _ring_corners(J):
    """The outer kerb of a roundabout between each arm and the next one anticlockwise: from arm i's
    left kerb in along the arm, round a corner onto the ring, along it, and out to arm i+1's right
    kerb. Also sets each arm's kerb and pavement edge points."""
    c0 = J.at.copy()
    Ro, rf = J.Ro, J.jp.corner
    for a in J.arms:
        r = a["road"].traffic_road
        u = a["u"]
        right = Vector((u.y, -u.x, 0.0))
        h = half_width(r)
        p = a["p"].copy(); p.z = c0.z
        a["kerb_r"], a["kerb_l"] = p + right * h, p - right * h
        a["out_r"], a["out_l"] = p + right * (h + r.pavement), p - right * (h + r.pavement)
        a["kerb_h"] = r.kerb

    def ang(v):
        return math.atan2(v.y - c0.y, v.x - c0.x)

    def on_circle(t):
        return c0 + Vector((math.cos(t), math.sin(t), 0.0)) * Ro
    m = len(J.arms)
    out = []
    if m < 2:
        return out
    for i, a in enumerate(J.arms):
        b = J.arms[(i + 1) % m]
        ka, kb = a["kerb_l"], b["kerb_r"]
        A, B = _ring_hit(ka, a["u"], c0, Ro), _ring_hit(kb, b["u"], c0, Ro)
        if A is None or B is None:
            out.append([ka, kb])
            continue
        fa, fb = min(rf, (ka - A).length), min(rf, (kb - B).length)
        La, Lb = A + a["u"] * fa, B + b["u"] * fb
        ta, tb = ang(A) + fa / Ro, ang(B) - fb / Ro
        span = (tb - ta) % (2 * math.pi)
        sep = (ang(b["p"]) - ang(a["p"])) % (2 * math.pi)
        pts = [ka]
        if (ka - La).length > 0.05:
            pts.append(La)
        if span > sep:
            # The arms are so close that their corners meet: one curve between them.
            pts += _bez(La, (A + B) / 2, Lb, 12)[1:]
        else:
            pts += _bez(La, A, on_circle(ta), 8)[1:]
            n = max(2, int(span * Ro / 0.6))
            pts += [on_circle(ta + span * k / n) for k in range(1, n)]
            pts += _bez(on_circle(tb), B, Lb, 8)
        if (kb - Lb).length > 0.05:
            pts.append(kb)
        for q in pts:
            q.z = c0.z
        out.append(pts)
    return out


def _quintic(p0, d0, p3, d3, n=48, k=1.13):
    """A path from p0 heading d0 to p3 heading d3, straight at both ends (no curvature), so the
    steering winds on and off."""
    h = (p3 - p0).length * k
    v0, v1 = d0 * h, d3 * h
    out = []
    for f in (i / n for i in range(n + 1)):
        f3, f4, f5 = f ** 3, f ** 4, f ** 5
        out.append(p0 * (1 - 10 * f3 + 15 * f4 - 6 * f5) + v0 * (f - 6 * f3 + 8 * f4 - 3 * f5)
                   + v1 * (-4 * f3 + 7 * f4 - 3 * f5) + p3 * (10 * f3 - 15 * f4 + 6 * f5))
    return out


def _path_vmax(pts, vmax):
    """The speed a path allows: about TURN_ACC sideways at its tightest (at least 9 km/h)."""
    kmax = 0.0
    for x, y, z in zip(pts, pts[1:], pts[2:]):
        u, w = (y - x).xy, (z - y).xy
        if u.length > 1e-6 and w.length > 1e-6:
            kmax = max(kmax, abs(u.angle_signed(w, 0.0)) / ((u.length + w.length) / 2))
    return min(vmax, max(2.5, math.sqrt(TURN_ACC / kmax))) if kmax > 1e-4 else vmax


def _ring_turns(J, tracks, incoming, outgoing):
    """The paths through a roundabout: from each arm's kerb lane in, a curve onto the ring, round it
    and a curve out to the kerb lane of every other arm."""
    c0 = J.at
    rc, dr = J.rc, J.dir
    tau = 2 * math.pi

    def ang(p):
        return math.atan2(p.y - c0.y, p.x - c0.x)

    def on_ring(t, z):
        return Vector((c0.x + rc * math.cos(t), c0.y + rc * math.sin(t), z))

    def tangent(t):
        return Vector((-math.sin(t), math.cos(t), 0.0)) * dr

    def kerb_lane(lst):
        n = max(t.k for t in lst) + 1
        return next((t for t in lst if t.k == n - 1), lst[0])
    # Where the lanes meet the ring, so that a path coming in from one arm keeps clear of those going
    # out to the next: each curve takes at most 40% of the way between them.
    in_at, out_at = [], []
    for b in J.arms:
        lst = incoming.get((id(J), b["index"]), [])
        if lst:
            in_at.append(ang(kerb_lane(lst).pos(kerb_lane(lst).length)[0]))
        lst = outgoing.get((id(J), b["index"]), [])
        if lst:
            out_at.append(ang(kerb_lane(lst).pos(0.0)[0]))

    def room(t, others, way):
        gaps = [(way * (o - t)) % tau for o in others]
        gaps = [g for g in gaps if g > 0.05]
        return 0.4 * min(gaps) if gaps else 0.75
    for a in J.arms:
        ins = incoming.get((id(J), a["index"]), [])
        if not ins:
            continue
        n_in = max(t.k for t in ins) + 1
        for tin in ins:
            if tin.k != n_in - 1:
                continue                             # one lane round: only the kerb lane goes on
            p0, d0 = tin.pos(tin.length)
            # Onto the ring a little on round from the arm, as a right (left) turn would take it.
            te = ang(p0) + dr * min(0.75, max(0.5, (p0 - c0).xy.length - rc) / rc,
                                    room(ang(p0), out_at, dr))
            for b in J.arms:
                if b is a:
                    continue
                outs = outgoing.get((id(J), b["index"]), [])
                if not outs:
                    continue
                n_out = max(t.k for t in outs) + 1
                tout = next((t for t in outs if t.k == n_out - 1), outs[0])
                p3, d3 = tout.pos(0.0)
                turn_ang = math.atan2(d0.x * d3.y - d0.y * d3.x, d0.dot(d3))
                if abs(turn_ang) > 2.6:
                    continue                         # no U-turns
                turn = "S" if abs(turn_ang) < 0.6 else ("L" if turn_ang > 0 else "R")
                tx = ang(p3) - dr * min(0.75, max(0.5, (p3 - c0).xy.length - rc) / rc,
                                        room(ang(p3), in_at, -dr))
                span = (dr * (tx - te)) % tau
                if span > 2 * math.pi - 0.1:
                    span = 0.05                      # next arm: off again almost as soon as on
                entry = _quintic(p0, d0, on_ring(te, p0.z), tangent(te), 24)
                n = max(2, int(span * rc / 0.5))
                arc = [on_ring(te + dr * span * k / n, p0.z + (p3.z - p0.z) * k / n) for k in range(1, n + 1)]
                tx = te + dr * span
                leave = _quintic(arc[-1], tangent(tx), p3, d3, 24)[1:]
                pts = entry + arc + leave
                acc = [0.0]
                for x, y in zip(pts, pts[1:]):
                    acc.append(acc[-1] + (y - x).length)
                t = _new_track(tracks, "turn")
                t.pts, t.acc, t.length = pts, acc, acc[-1]
                t.turn, t.junction, t.arm_in, t.exit, t.src = turn, J, a["index"], tout, tin
                t.bike = tin.bike
                t.tram = tin.tram and tram_middle(tin.road.traffic_road)
                t.ring_in = acc[len(entry) - 1]
                t.ring_out = acc[len(entry) - 1 + len(arc)]
                t.ring_x0 = rc * ((dr * te) % tau)
                t.vmax = _path_vmax(pts, tin.vmax)
                tin.turns.append(t)


def _band_corner(J, i, off, r):
    """The way round the outside of a roundabout between arm i and the next one anticlockwise, off
    in from the kerb, on a circle of radius r: (in along arm i to the circle, the angles it is on the
    circle between, out from the circle along arm i+1); the circle part None where the corners meet."""
    c0 = J.at.copy()
    a, b = J.arms[i], J.arms[(i + 1) % len(J.arms)]

    def kerb(arm, side):
        u = arm["u"]
        right = Vector((u.y, -u.x, 0.0))
        h = half_width(arm["road"].traffic_road) - off
        p = arm["p"].copy(); p.z = c0.z
        return p + right * h * side

    def ang(v):
        return math.atan2(v.y - c0.y, v.x - c0.x)

    def on_circle(t):
        return c0 + Vector((math.cos(t), math.sin(t), 0.0)) * r
    ka, kb = kerb(a, -1), kerb(b, 1)
    A, B = _ring_hit(ka, a["u"], c0, r), _ring_hit(kb, b["u"], c0, r)
    rf = J.jp.corner + off
    if A is None or B is None:
        return [ka], None, [kb]
    fa, fb = min(rf, (ka - A).length), min(rf, (kb - B).length)
    La, Lb = A + a["u"] * fa, B + b["u"] * fb
    ta, tb = ang(A) + fa / r, ang(B) - fb / r
    span = (tb - ta) % (2 * math.pi)
    sep = (ang(b["p"]) - ang(a["p"])) % (2 * math.pi)
    first = [ka] + ([La] if (ka - La).length > 0.05 else [])
    if span > sep:
        mid = _bez(La, (A + B) / 2, Lb, 12)
        return first + mid[1:7], None, mid[6:-1] + [Lb] + ([kb] if (kb - Lb).length > 0.05 else [])
    first += _bez(La, A, on_circle(ta), 8)[1:]
    last = _bez(on_circle(tb), B, Lb, 8) + ([kb] if (kb - Lb).length > 0.05 else [])
    for q in first + last:
        q.z = c0.z
    return first, (ta, tb), last


def _ring_band_turns(J, tracks, bike_in, bike_out):
    """Bikes on a roundabout's cycle lane: from each arm's cycle lane along the kerb onto the lane
    round the outside, round it and out along the kerb to the cycle lane of every other arm."""
    c0 = J.at
    rb, dr, tau = J.rb, J.dir, 2 * math.pi
    m = len(J.arms)
    if m < 2:
        return

    def on_circle(t, z):
        return Vector((c0.x + rb * math.cos(t), c0.y + rb * math.sin(t), z))
    off = J.band / 2
    cor = [_band_corner(J, i, off, rb) for i in range(m)]
    for ia, a in enumerate(J.arms):
        for tin in bike_in.get((id(J), a["index"]), []):
            p0, d0 = tin.pos(tin.length)
            for ib, b in enumerate(J.arms):
                if b is a:
                    continue
                for tout in bike_out.get((id(J), b["index"]), []):
                    p3, d3 = tout.pos(0.0)
                    # the cycle lane on the same side of the road as the bike, round the way the cars go
                    side_in = (p0 - a["p"]).xy.cross(d0.xy)
                    side_out = (p3 - b["p"]).xy.cross(d3.xy)
                    if side_in * side_out < 0:
                        continue
                    if dr > 0:
                        cin, cout = cor[ia], cor[(ib - 1) % m]
                        lead, ta = cin[0], cin[1][0] if cin[1] else None
                        tail, tb = cout[2], cout[1][1] if cout[1] else None
                    else:
                        cin, cout = cor[(ia - 1) % m], cor[ib]
                        lead, ta = cin[2][::-1], cin[1][1] if cin[1] else None
                        tail, tb = cout[0][::-1], cout[1][0] if cout[1] else None
                    if ta is None or tb is None:
                        if (ib - ia) % m != (1 if dr > 0 else m - 1):
                            continue
                        arc = []                         # corners that meet: straight round to the next arm
                    else:
                        span = (dr * (tb - ta)) % tau
                        if span > tau - 0.05:
                            span = 0.0
                        n = max(2, int(span * rb / 0.5))
                        arc = [on_circle(ta + dr * span * k / n, p0.z) for k in range(1, n)]
                    pts = [p0] + [q.copy() for q in lead[1:]] + arc + [q.copy() for q in tail[:-1]] + [p3]
                    for q in pts:
                        q.z = p0.z
                    clean = [pts[0]]
                    for q in pts[1:]:
                        if (q - clean[-1]).length > 0.05:
                            clean.append(q)
                    pts = clean
                    acc = [0.0]
                    for x, y in zip(pts, pts[1:]):
                        acc.append(acc[-1] + (y - x).length)
                    t = _new_track(tracks, "turn")
                    t.pts, t.acc, t.length = pts, acc, acc[-1]
                    turn_ang = math.atan2(d0.x * d3.y - d0.y * d3.x, d0.dot(d3))
                    t.turn = "S" if abs(turn_ang) < 0.6 else ("L" if turn_ang > 0 else "R")
                    t.junction, t.arm_in, t.exit, t.src = J, a["index"], tout, tin
                    t.bike = True
                    t.band = True
                    # on the band's own ring, from where it is on the circle until it leaves it
                    t.ring_in = acc[max(0, len(lead) - 1)]
                    t.ring_out = acc[max(0, len(pts) - len(tail))]
                    t0 = ta if ta is not None else math.atan2(p0.y - c0.y, p0.x - c0.x)
                    t.ring_x0 = rb * ((dr * t0) % tau)
                    t.vmax = _path_vmax(pts, tin.vmax)
                    tin.turns.append(t)


def _untangle(pts):
    """An offset line where it would fold over itself (round a tight inside bend) cut short: the
    points of the fold all go to where it crosses itself."""
    out = [p.copy() for p in pts]
    n = len(out)

    def cross(a, b, c, d):
        r, s = b - a, d - c
        den = r.x * s.y - r.y * s.x
        if abs(den) < 1e-12:
            return None
        t = ((c.x - a.x) * s.y - (c.y - a.y) * s.x) / den
        u = ((c.x - a.x) * r.y - (c.y - a.y) * r.x) / den
        return t if 0.0 <= t <= 1.0 and 0.0 <= u <= 1.0 else None
    i = 0
    while i < n - 3:
        hit = None
        for j in range(n - 2, i + 1, -1):
            t = cross(out[i], out[i + 1], out[j], out[j + 1])
            if t is not None:
                hit = j
                break
        if hit is not None:
            q = out[i].lerp(out[i + 1], t)
            for k in range(i + 1, hit + 1):
                out[k] = q.copy()
            i = hit + 1
        else:
            i += 1
    return out


def _clip_convex(poly, n, d):
    """The part of a convex polygon (plan, in order) where n . p >= d."""
    out = []
    k_n = len(poly)
    for k in range(k_n):
        a, b = poly[k], poly[(k + 1) % k_n]
        da, db = n.dot(a) - d, n.dot(b) - d
        if da >= 0.0:
            out.append(a)
        if (da >= 0.0) != (db >= 0.0):
            out.append(a.lerp(b, da / (da - db)))
    return out


def _ring_band_paint(J, bm, dense):
    """A roundabout's cycle lane: red along the kerb all round (round the corners and across the
    mouths of the arms), a dashed white line on its inner edge, and its outer edge across the mouths."""
    c0 = J.at
    Ro, w, tau = J.Ro, J.band, 2 * math.pi
    red, paint = Vector((0, 0, 0.003)), Vector((0, 0, 0.005))

    def ang(p):
        return math.atan2(p.y - c0.y, p.x - c0.x)

    def circle(t, r):
        return Vector((c0.x + r * math.cos(t), c0.y + r * math.sin(t), c0.z))

    def strip(outer, inner, mat, lift):
        lo = [bm.verts.new(p + lift) for p in outer]
        li = [bm.verts.new(p + lift) for p in inner]
        for k in range(len(outer) - 1):
            try:
                bm.faces.new((lo[k], lo[k + 1], li[k + 1], li[k])).material_index = mat
            except ValueError:
                pass

    def dashes(pts, on=1.0, off=1.0, half=0.06):
        """A dashed line along pts (in order)."""
        acc = [0.0]
        for x, y in zip(pts, pts[1:]):
            acc.append(acc[-1] + (y - x).length)
        s = 0.3
        while s + on <= acc[-1]:
            seg = [p for p, a in zip(pts, acc) if s < a < s + on]
            ends = []
            for x in (s, s + on):
                k = max(0, min(len(acc) - 2, bisect.bisect_right(acc, x) - 1))
                f = (x - acc[k]) / max(1e-9, acc[k + 1] - acc[k])
                ends.append(pts[k].lerp(pts[k + 1], min(1.0, max(0.0, f))))
            line = [ends[0]] + seg + [ends[1]]
            nrm = []
            for k in range(len(line)):
                d = line[min(len(line) - 1, k + 1)] - line[max(0, k - 1)]
                d = Vector((-d.y, d.x, 0.0))
                nrm.append(d.normalized() * half if d.length > 1e-9 else Vector((0, 0, 0)))
            strip([p + n for p, n in zip(line, nrm)], [p - n for p, n in zip(line, nrm)], 3, paint)
            s += on + off
    m = len(J.arms)
    spans = []
    for i in range(m):
        cor = J.corners[i] if i < len(J.corners) else []
        if len(cor) < 2:
            continue
        pts = dense(cor, 0.4)
        inner = []
        for k in range(len(pts)):
            d = pts[min(len(pts) - 1, k + 1)] - pts[max(0, k - 1)]
            d = Vector((-d.y, d.x, 0.0))                 # (to the left going round: into the carriageway)
            inner.append(pts[k] + (d.normalized() * w if d.length > 1e-9 else Vector()))
        inner = _untangle(inner)
        strip(pts, inner, 4, red)
        dashes(inner)
        _, tt, _ = _band_corner(J, i, 0.0, Ro)
        if tt is not None:
            spans.append(tt)
    # across the mouths: from where one corner comes onto the ring to where the next leaves it
    for i, (ta, tb) in enumerate(spans):
        t0 = tb
        t1 = spans[(i + 1) % len(spans)][0]
        span = (t1 - t0) % tau
        if span > math.pi or len(spans) < 2:
            continue
        n = max(2, int(span * Ro / 0.4))
        outer = [circle(t0 + span * k / n, Ro) for k in range(n + 1)]
        inner = [circle(t0 + span * k / n, Ro - w) for k in range(n + 1)]
        strip(outer, inner, 4, red)
        dashes(inner)
        dashes(outer)


def build_roundabout(J):
    """A roundabout's surface: the carriageway round a kerbed island, kerbed corners with pavement
    between the arms, and give-way lines where cars come in."""
    bm = bmesh.new()
    Z = Vector((0, 0, 1))
    c0 = J.at
    kh = max([a["kerb_h"] for a in J.arms] + [0.12])

    def ang(p):
        return math.atan2(p.y - c0.y, p.x - c0.x)

    def dense(pts, step=0.6):
        out = [pts[0]]
        for p in pts[1:]:
            n = max(1, int(math.ceil((p - out[-1]).length / step)))
            q0 = out[-1]
            out += [q0.lerp(p, k / n) for k in range(1, n + 1)]
        return out
    # The carriageway: from the island out to the arms' mouths and the corners.
    outer = []
    for i, a in enumerate(J.arms):
        cor = J.corners[i] if i < len(J.corners) else [a["kerb_l"]]
        outer += dense([a["kerb_r"], a["kerb_l"]])[:-1]
        outer += dense(cor)[:-1]
    clean = []
    for p in outer:
        if not clean or (p - clean[-1]).length > 0.02:
            clean.append(p)
    if len(clean) > 2 and (clean[0] - clean[-1]).length < 0.02:
        clean.pop()
    ov = [bm.verts.new(p) for p in clean]
    iv = [bm.verts.new(c0 + Vector((math.cos(ang(p)), math.sin(ang(p)), 0.0)) * J.Ri) for p in clean]
    n = len(clean)
    for k in range(n):
        k1 = (k + 1) % n
        if (ov[k].co - ov[k1].co).length < 1e-4:
            continue
        try:
            bm.faces.new((iv[k], ov[k], ov[k1], iv[k1])).material_index = 0
        except ValueError:
            pass
    # The island: a kerb round it, paved on top; cut through where trams cross it, their bed between.
    m = max(24, int(2 * math.pi * J.Ri / 0.4))
    ring = [c0 + Vector((math.cos(2 * math.pi * k / m), math.sin(2 * math.pi * k / m), 0.0)) * J.Ri for k in range(m)]
    cuts = []                                           # (point on the axis, unit normal) of each corridor
    if J.jp.tram_way != 'ROUND':
        for a in J.arms:
            if tram_middle(a["road"].traffic_road):
                nrm = Vector((-a["u"].y, a["u"].x, 0.0)).normalized()
                q = a["p"].copy(); q.z = c0.z
                if not any(abs(nrm.dot(n2)) > 0.99 and abs(nrm.dot(q - q2)) < 0.5 for q2, n2 in cuts):
                    cuts.append((q, nrm))
    pieces = [ring]
    for q, nrm in cuts:
        nxt = []
        for poly in pieces:
            for sg in (1, -1):
                part = _clip_convex(poly, nrm * sg, nrm.dot(q) * sg + TRAM_BED)
                if len(part) >= 3:
                    nxt.append(part)
        pieces = nxt
    for poly in pieces:
        lo = [bm.verts.new(p) for p in poly]
        hi = [bm.verts.new(p + Z * kh) for p in poly]
        k_n = len(poly)
        for k in range(k_n):
            k1 = (k + 1) % k_n
            bm.faces.new((lo[k], lo[k1], hi[k1], hi[k])).material_index = 2
        bm.faces.new(hi).material_index = 1
    for q, nrm in cuts:                                 # the tram bed across
        bed = _clip_convex(_clip_convex(ring, nrm, nrm.dot(q) - TRAM_BED), -nrm, -nrm.dot(q) - TRAM_BED)
        if len(bed) >= 3:
            bm.faces.new([bm.verts.new(p + Z * 0.002) for p in bed]).material_index = 5
    # Kerbs and pavement round the corners.
    for i, cor in enumerate(J.corners):
        a, b = J.arms[i], J.arms[(i + 1) % len(J.arms)]
        pw = max(a["road"].traffic_road.pavement, b["road"].traffic_road.pavement, 0.3)
        pts = dense(cor, 0.5)
        offs = []
        for k in range(len(pts)):
            d = pts[min(len(pts) - 1, k + 1)] - pts[max(0, k - 1)]
            d = Vector((d.y, -d.x, 0.0))
            offs.append(d.normalized() if d.length > 1e-9 else Vector((0, 0, 0)))
        edge = _untangle([p + o * pw for p, o in zip(pts, offs)])
        lo = [bm.verts.new(p) for p in pts]
        hi = [bm.verts.new(p + Z * kh) for p in pts]
        oh = [bm.verts.new(p + Z * kh) for p in edge]
        ol = [bm.verts.new(p) for p in edge]
        for k in range(len(pts) - 1):
            for (x, y, mat) in ((lo, hi, 2), (hi, oh, 1), (oh, ol, 2)):
                try:
                    bm.faces.new((x[k], x[k + 1], y[k + 1], y[k])).material_index = mat
                except ValueError:
                    pass
    if J.band:
        _ring_band_paint(J, bm, dense)
    # Give way: shark teeth across the lanes coming in, where the arm meets the ring, pointing at the
    # drivers who have to wait.
    lift = Z * 0.004
    for a in J.arms:
        u = a["u"]
        side = a["kerb_l"] if J.dir > 0 else a["kerb_r"]
        mid = a["p"].copy(); mid.z = c0.z
        across = side - mid
        L = across.length
        if L < 0.5:
            continue
        ax = across / L
        n = max(1, int((L - 0.2) / 0.75))
        step = (L - 0.2) / n
        for k in range(n):
            q = mid + ax * (0.1 + step * (k + 0.5)) + u * 0.3 + lift
            v = [bm.verts.new(x) for x in (q - ax * 0.25, q + ax * 0.25, q + u * 0.6)]
            bm.faces.new(v if (ax.cross(u)).z > 0 else v[::-1]).material_index = 3
    bmesh.ops.remove_doubles(bm, verts=bm.verts, dist=0.002)
    bmesh.ops.dissolve_degenerate(bm, dist=0.002, edges=bm.edges)
    bm.normal_update()
    me = bpy.data.meshes.new(J.ob.name + " Surface")
    bm.to_mesh(me)
    bm.free()
    for mt in road_materials():
        me.materials.append(mt)
    return _own_object(J.ob.name, "Junction", me, J.ob.name + " Surface")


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

_SCENE = [None]                 # the scene being built


def _scene():
    return _SCENE[0] or bpy.context.scene


def _named(cols, name):
    """The collection called `name` (or name.001...: every scene has its own)."""
    return next((c for c in cols if c.name == name or c.name.rpartition(".")[0] == name), None)


def _root(create=True):
    """The scene's collection of everything built."""
    scene = _scene()
    col = _named(scene.collection.children_recursive, ROOT)
    if col is None and create:
        col = bpy.data.collections.get(ROOT)
        if col is None or col.library or any(col in s.collection.children_recursive for s in bpy.data.scenes):
            col = bpy.data.collections.new(ROOT)
        scene.collection.children.link(col)
    return col


def _part(name, create=True):
    """A collection in the scene's traffic collection ("Traffic Cars", "Traffic People")."""
    root = _root(create)
    if root is None:
        return None
    col = _named(root.children, name)
    if col is None and create:
        col = bpy.data.collections.new(name)
        root.children.link(col)
    return col


def _built():
    """The objects of the scene, with those built for it wherever they are now."""
    out = dict.fromkeys(_scene().objects)
    root = _root(False)
    if root is not None:
        out.update(dict.fromkeys(root.all_objects))
    return list(out)


def _owned(tag, kind):
    return [o for o in _built() if o.get("traffic_owner") == tag and o.get("traffic_kind") == kind]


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


def _drop_action(act):
    """Remove the keys of something built that nothing uses any more."""
    if act is not None and act.users == 0:
        bpy.data.actions.remove(act)


def _clear_owned(keep):
    """Remove generated objects whose (owner, kind) is not in keep."""
    for o in _built():
        tag, kind = o.get("traffic_owner"), o.get("traffic_kind")
        if tag is None or kind == "Car" or (tag, kind) in keep:
            continue
        data = o.data
        act = o.animation_data.action if o.animation_data else None
        bpy.data.objects.remove(o)
        _drop_action(act)
        if isinstance(data, bpy.types.Mesh) and data.users == 0:
            bpy.data.meshes.remove(data)


def _samples(line, a, b):
    k = max(1, int(math.ceil((b - a) / STEP)))
    return [a + (b - a) * i / k for i in range(k + 1)]


def _kerb_ramps(r, pieces, extra):
    """Dropped kerbs (ramps down to the road) where people cross: (s from, s to, flare) along the road.
    At a junction the ramp keeps clear of the corner, which stays at kerb height."""
    out = []
    for s_x, zh, lit in extra:
        core = max(0.5, zh - 0.3)
        out.append((s_x - core, s_x + core, 0.9))
    for cr in road_crossings(r):
        core = ZEBRA / 2 - 0.3
        out.append((cr.s - core, cr.s + core, 0.9))
    for a, b, ea, eb in pieces:
        for J, at_s, sgn in ((ea, a, 1), (eb, b, -1)):
            if J is None or not J.signals:
                continue
            p0, p1 = at_s + sgn * 1.0, at_s + sgn * ZEBRA
            out.append((min(p0, p1), max(p0, p1), 0.9))
    return out


def ground_buffers(scene):
    """The street surfaces (roads, junctions) as float32 xyz and int32 triangles, for people to walk on."""
    import numpy as np
    cos, tris, nv = [], [], 0
    for o in scene.objects:
        if o.type != 'MESH' or o.get("traffic_kind") not in ("Road", "Junction"):
            continue
        me = o.data
        if not me.polygons:
            continue
        me.calc_loop_triangles()
        n = len(me.vertices)
        co = np.empty(n * 3, np.float32)
        me.vertices.foreach_get("co", co)
        mw = np.array(o.matrix_world, np.float32)
        co = co.reshape(-1, 3) @ mw[:3, :3].T + mw[:3, 3]
        tr = np.empty(len(me.loop_triangles) * 3, np.int32)
        me.loop_triangles.foreach_get("vertices", tr)
        cos.append(co.ravel())
        tris.append(tr + nv)
        nv += n
    if not cos:
        return None
    return (np.concatenate(cos).astype(np.float32).tobytes(), np.concatenate(tris).astype(np.int32).tobytes())


def build_road(curve, line, pieces, juncs, extra=()):
    """The street surface: carriageway, kerbs, pavements, markings. extra: walk-line crossings on it,
    (s, half length along the road, with lights)."""
    r = curve.traffic_road
    if not r.surface:
        me = bpy.data.meshes.new(curve.name + " Road")
        return _own_object(curve.name, "Road", me, curve.name + " Road")
    half = half_width(r)
    pw, kb = r.pavement, r.kerb
    ramps = _kerb_ramps(r, pieces, extra) if pw > 0.6 and kb > 0.0 else []
    rd = min(1.4, pw - 0.3)
    cw = car_half(r)
    # Kerb to kerb at road level: the car lanes, and a red cycle lane on each side (painted), or a red
    # cycle path behind a kerbed strip (separate).
    if r.bike == 'LANE':
        mid = [(-half, 0.0, 4), (-cw, 0.0, 0), (cw, 0.0, 4), (half, 0.0, 2)]
    sb, sh = cw + r.bike_strip, max(kb, 0.1)
    med = median_half(r)
    plats = tram_platforms(r, line.length)

    def centre(d, s):
        """The car lanes, and in the middle the tram bed with a platform (at a stop) or grass beside it."""
        if med <= 0.0:
            return [(-cw, 0.0, 0)]
        plat = any(p0 <= s <= p1 for p0, p1 in plats)
        top, mat = (0.26, 1) if plat else (sh, 6)
        if d > 0.5:
            mat = 1                              # paved where people cross
        z = top * (1.0 - d) + 0.01 * d          # dropped where people cross
        return [(-cw, 0.0, 0), (-med, 0.0, 2), (-med, z, mat), (-TRAM_BED, z, 2), (-TRAM_BED, 0.0, 5),
                (TRAM_BED, 0.0, 2), (TRAM_BED, z, mat), (med, z, 2), (med, 0.0, 0)]

    def mid_at(d, s=0.0):
        c = centre(d, s)
        if r.bike == 'LANE':
            return [(-half, 0.0, 4)] + c + [(cw, 0.0, 4), (half, 0.0, 2)]
        if r.bike == 'PATH':
            z = sh * (1.0 - d) + 0.01 * d        # the separator dropped where people cross
            return [(-half, 0.0, 4), (-sb, 0.0, 2), (-sb, z, 1), (-cw, z, 2)] + c + [
                    (cw, 0.0, 2), (cw, z, 1), (sb, z, 2), (sb, 0.0, 4), (half, 0.0, 2)]
        c = [(-half, 0.0, 0)] + c[1:]
        return c + [(half, 0.0, 2)]

    def prof_at(d, s=0.0):
        """The cross-section; d: how far the kerb is dropped (1 at a crossing, for a ramp)."""
        mid = mid_at(d, s)
        if pw <= 0.0:
            return [(-half, kb, 2)] + mid + [(half, kb, 0)]
        if pw <= 0.6 or kb <= 0.0:
            return [(-half - pw, 0.0, 2), (-half - pw, kb, 1), (-half, kb, 2)] + mid + [
                    (half, kb, 1), (half + pw, kb, 2), (half + pw, 0.0, 0)]
        ke = kb * (1.0 - d) + 0.01 * d
        return [(-half - pw, 0.0, 2), (-half - pw, kb, 1), (-half - rd, kb, 1), (-half, ke, 2)] + mid + [
                (half, ke, 1), (half + rd, kb, 1), (half + pw, kb, 2), (half + pw, 0.0, 0)]

    def drop(s):
        d = 0.0
        for c0, c1, fl in ramps:
            if c0 <= s <= c1:
                return 1.0
            g = c0 - s if s < c0 else s - c1
            if g < fl:
                d = max(d, 1.0 - g / fl)
        return d

    bm = bmesh.new()
    for a, b, ea, eb in pieces:
        rows, profs = [], []
        ss = set(_samples(line, a, b))
        for c0, c1, fl in ramps:
            ss.update(x for x in (c0 - fl, c0, c1, c1 + fl) if a < x < b)
        for p0, p1 in plats:
            ss.update(x for x in (p0 - 0.3, p0, p1, p1 + 0.3) if a < x < b)
        for s in sorted(ss):
            p, t, n = line.at(s)
            prof = prof_at(drop(s), s)
            profs.append(prof)
            rows.append([bm.verts.new(p + n * o + Vector((0, 0, z))) for o, z, _ in prof])
        for i in range(len(rows) - 1):
            ra, rb = rows[i], rows[i + 1]
            prof = profs[i]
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
    blocked = [(cr.s - ZEBRA / 2 - STOP_BACK - 0.4, cr.s + ZEBRA / 2 + STOP_BACK + 0.4) for cr in road_crossings(r)]
    zebras, stops = [], []
    for s_x, zh, lit in extra:
        zebras.append((s_x - zh, s_x + zh))
        blocked.append((s_x - zh - STOP_BACK - 0.4, s_x + zh + STOP_BACK + 0.4))
        if lit:
            for d in ((1,) if r.one_way else (1, -1)):
                stops.append((s_x - zh - STOP_BACK if d > 0 else s_x + zh + STOP_BACK, d))
    for cr in road_crossings(r):
        zebras.append((cr.s - ZEBRA / 2, cr.s + ZEBRA / 2))
        for d in ((1,) if r.one_way else (1, -1)):
            stops.append((cr.s - ZEBRA / 2 - STOP_BACK if d > 0 else cr.s + ZEBRA / 2 + STOP_BACK, d))
    for a, b, ea, eb in pieces:
        for J, at_s, sgn in ((ea, a, 1), (eb, b, -1)):
            if J is None:
                continue
            if J.signals:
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
        if not r.one_way and med <= 0.0:
            (solid if r.lanes > 1 else dashed)(0.0, 0.12)
        if r.bike == 'LANE':
            for sg in (-1, 1):
                solid(sg * (car_half(r) - 0.08), 0.15)
        for d, k, o in lanes:
            if k < r.lanes - 1:
                nxt = [x for x in lanes if x[0] == d and x[1] == k + 1][0][2]
                dashed((o + nxt) / 2, 0.12)
    for z0, z1 in zebras:
        o = -half + 0.25
        while o + 0.5 <= half - 0.15:
            if med <= 0.0 or abs(o + 0.25) > med + 0.25:       # not over the tram bed and its platforms (none painted there)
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
    if J.ring:
        return build_roundabout(J)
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
        if co is not None and (co - a["out_l"]).dot(-a["u"]) < 0.0:
            # Pavements wider than the corner is set back: the two arms' pavements already overlap
            # beyond the corner, so the corner only fills up to where the arms' ends meet (its outer
            # edge would otherwise run the other way round and fold the surface over itself).
            ra = Vector((a["u"].y, -a["u"].x, 0.0))
            rb = Vector((b["u"].y, -b["u"].x, 0.0))
            x = _meet(a["kerb_l"], -ra, b["kerb_r"], rb)
            if x is None:
                x = (a["kerb_l"] + b["kerb_r"]) / 2
            outer = [x.copy() for _ in kerb]
        else:
            if co is None or (co - J.at).length > 3 * J.R:
                co = (a["out_l"] + b["out_r"]) / 2
            outer = _bez(a["out_l"], co, b["out_r"])
        kh = max(a["kerb_h"], b["kerb_h"])
        lo = [bm.verts.new(v) for v in kerb]
        hi = [bm.verts.new(v + Z * kh) for v in kerb]
        oh = [bm.verts.new(v + Z * kh) for v in outer]
        ol = [bm.verts.new(v) for v in outer]
        for k in range(len(kerb) - 1):
            for (x, y, mat) in ((lo, hi, 2), (hi, oh, 1), (oh, ol, 2)):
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


def _put_signal(scene, bm, parts, r, base, face, across, with_walk=True, arrow=0):
    """A signal at base for the cars coming along -face: a simple one into bm, or a detailed one to parts;
    over the road on an arm where the street asks for it."""
    if not detailed(scene):
        _signal_head(bm, base, face, across, with_walk, arrow)
        return
    # The arm reaches to the middle of the lanes coming in (all of them on a wide street).
    reach = 0.45 + bike_room(r) + r.lanes * r.lane_width / 2 if r.overhead else 0.0
    parts.append(("signal", (reach, arrow, 1 if face.cross(Vector((0, 0, 1))).dot(across) > 0 else -1,
                             0 if with_walk else 1), base, face))


def _signal_object(tag, kind, bm, state_fn, scene, parts=()):
    """Mesh + light states keyed over the scene's frames; state_fn(t) -> (cars, walkers)."""
    if parts:
        bm.free()
        me = street_mesh("%s %s" % (tag, kind), parts, detailed_signal_materials())
    else:
        me = bpy.data.meshes.new("%s %s" % (tag, kind))
        bm.to_mesh(me)
        bm.free()
        for mt in signal_materials():
            me.materials.append(mt)
    ob = _own_object(tag, kind, me)
    if ob.animation_data:
        act = ob.animation_data.action
        ob.animation_data_clear()
        _drop_action(act)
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
        for ci, cr in enumerate(road_crossings(r)):
            if not cr.signals:
                continue
            bm, parts = bmesh.new(), []
            for d in ((1,) if r.one_way else (1, -1)):
                sl = cr.s - ZEBRA / 2 - STOP_BACK - 0.4 if d > 0 else cr.s + ZEBRA / 2 + STOP_BACK + 0.4
                p, t, n = line.at(sl)
                fwd = t * d
                right = -n * d if r.drive == 'RIGHT' else n * d
                _put_signal(scene, bm, parts, r, p + right * (half + 0.45) + Z * r.kerb, -fwd, -right)
            tag = "%s crossing %d" % (curve.name, ci)
            _signal_object(tag, "Signals", bm, lambda t, cr=cr: signal_state(cr, t), scene, parts)
            keep.add((tag, "Signals"))
    for J in juncs:
        if not J.signals:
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
            bm, parts = bmesh.new(), []
            arrow = (1 if r.drive == 'RIGHT' else -1) if (J.jp.arrow > 0 and a.get("opposite") is not None) else 0
            _put_signal(scene, bm, parts, r, p + right * (half_width(r) + 0.45) + Z * r.kerb, u, -right, arrow=arrow)
            tag = "%s arm %d" % (J.ob.name, a["index"])
            n, g = len(J.groups), J.group_of[a["index"]]
            def state(t, J=J, g=g, n=n):
                car, walk = arm_state(J.jp, n, g, t)
                far = arm_state(J.jp, n, g, t, True)[0]
                return car, walk, far == "G" and car != "G"
            _signal_object(tag, "Signals", bm, state, scene, parts)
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
        fc.keyframe_points.foreach_set("co", array.array('f', buf))
        fc.keyframe_points.foreach_set("interpolation", [0 if constant else 1] * n)
        fc.update()


def _native_keys(frames, steps, scene):
    """The keyframe channels of one car or person, made in C++."""
    return _native().keys(frames, steps, scene.frame_start, scene.frame_end)


# ---------------------------------------------------------------- tracks: lanes and turns

class Track:
    """Something a car drives along: a lane of a road stretch, or a turn through a junction."""
    __slots__ = ("id", "kind", "length", "cyclic", "line", "a", "b", "d", "k", "off", "road", "start", "end",
                 "turns", "stops", "exit", "turn", "junction", "arm_in", "vmax", "pts", "acc", "siblings", "src",
                 "yield_to", "clear", "ring_in", "ring_out", "ring_x0", "bike", "bike_conf", "bus", "tram", "occ_conf", "band")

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
    t.yield_to = t.clear = t.ring_in = t.ring_out = t.ring_x0 = None
    t.band = False
    t.bike, t.bike_conf, t.src, t.bus, t.tram, t.occ_conf = False, [], None, False, False, []
    t.vmax = 99.0
    tracks.append(t)
    return t


def make_tracks(roads, juncs, cuts):
    tracks = []
    incoming = {}            # (junction id, arm index) -> lane tracks coming in
    outgoing = {}
    bike_in, bike_out = {}, {}   # the same for cycle lanes
    tram_in, tram_out = {}, {}   # and for tram tracks in the middle of a street
    for curve, line in roads:
        r = curve.traffic_road
        vmax = r.speed / 3.6
        for a, b, ea, eb in pieces_of(line, cuts[curve.name]):
            group = {}
            for d, k, off, bike in ([(d, k, off, False) for d, k, off in lanes_of(r)] +
                                    [(d, 0, off, True) for d, off in bike_lanes_of(r)] +
                                    [(d, 0, off, None) for d, off in tram_tracks_of(r)]):
                own_tram = bike is None              # a tram track of its own (in the middle)
                bike = bool(bike)
                t = _new_track(tracks, "lane")
                t.line, t.a, t.b, t.d, t.k, t.off, t.road = line, a, b, d, k, off, curve
                t.length = b - a
                t.vmax = min(vmax, BIKE_SPEED) if bike else vmax
                t.bike = bike
                t.bus = r.bus and not bike and not own_tram and k == (r.lanes - 1)
                if t.bus:
                    # stops: the bus's middle level with the shelter
                    for st in bus_stops(r):
                        if a + 8.0 < st.s < b - 8.0:
                            ss = (st.s + 6.0 - a) if d > 0 else (b - (st.s - 6.0))
                            t.stops.append((ss, "bus", st.dwell))
                # In the kerb lane: not into a roundabout where trams cross the island (no way across
                # from the kerb lane).
                into_ring = any(e is not None and getattr(e, "ring", False) and e.jp.tram_way != 'ROUND'
                                for e in (ea, eb))
                t.tram = own_tram or (r.tram and not tram_middle(r) and not bike and k == (r.lanes - 1)
                                      and not into_ring)
                if t.tram:
                    # stops: the tram's middle level with the shelter
                    hl = TRAM_TYPE[1] / 2
                    for st in tram_stops(r):
                        if a + hl + 2.0 < st.s < b - hl - 2.0:
                            ss = (st.s + hl - a) if d > 0 else (b - (st.s - hl))
                            t.stops.append((ss, "tram", st.dwell))
                t.cyclic = line.cyclic and not cuts[curve.name]
                s_end, e_end = (b, eb) if d > 0 else (a, ea)
                s_beg, e_beg = (a, ea) if d > 0 else (b, eb)
                t.start = ("junction", e_beg, arm_at(e_beg, curve, s_beg)) if e_beg is not None else (
                    None if t.cyclic else ("open",))
                t.end = ("junction", e_end, arm_at(e_end, curve, s_end)) if e_end is not None else (
                    None if t.cyclic else ("open",))
                group.setdefault((d, "tram") if own_tram else (d, bike, off if bike else 0.0), {})[k] = t
                # mid-block crossings on this stretch
                for ci, cr in enumerate(road_crossings(r)):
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
                    (bike_in if bike else tram_in if own_tram else incoming).setdefault(
                        (id(J), arm["index"]), []).append(t)
                    if own_tram and J.ring:
                        pass                             # the ring gives way to the trams
                    elif J.signals:
                        n, g = len(J.groups), J.group_of[arm["index"]]
                        t.stops.append((t.length - (ZEBRA + STOP_BACK + 0.6), "jsignal",
                                        ((lambda tt, far, J=J, g=g, n=n: arm_state(J.jp, n, g, tt, far)[0]), J,
                                         arm["index"])))
                    else:
                        t.stops.append((t.length - 1.0, "giveway", (J, arm["index"])))
                if t.start and t.start[0] == "junction":
                    J, arm = t.start[1], t.start[2]
                    (bike_out if bike else tram_out if own_tram else outgoing).setdefault(
                        (id(J), arm["index"]), []).append(t)
            for d, ks in group.items():
                for k, t in ks.items():
                    t.siblings = ks
    # turns through each junction: from every lane coming in to the lanes going out of the other arms
    for J in juncs:
        if J.ring:
            _ring_turns(J, tracks, incoming, outgoing)
            if J.band:
                _ring_band_turns(J, tracks, bike_in, bike_out)
            else:
                _ring_turns(J, tracks, bike_in, bike_out)
            if J.jp.tram_way == 'ROUND':
                _ring_turns(J, tracks, tram_in, tram_out)
            else:
                _tram_turns(J, tracks, tram_in, tram_out)
            continue
        _bike_turns(J, tracks, bike_in, bike_out)
        _tram_turns(J, tracks, tram_in, tram_out)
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
                    # Quintic Hermite: straight at both ends (no curvature), so the steering winds on
                    # and off through the turn like on a real easement instead of snapping on at entry.
                    h = dist * 1.13
                    v0, v1 = d0 * h, d3 * h
                    pts = []
                    for f in (i / 48 for i in range(49)):
                        f3, f4, f5 = f ** 3, f ** 4, f ** 5
                        pts.append(p0 * (1 - 10 * f3 + 15 * f4 - 6 * f5) + v0 * (f - 6 * f3 + 8 * f4 - 3 * f5)
                                   + v1 * (-4 * f3 + 7 * f4 - 3 * f5) + p3 * (10 * f3 - 15 * f4 + 6 * f5))
                    acc = [0.0]
                    for x, y in zip(pts, pts[1:]):
                        acc.append(acc[-1] + (y - x).length)
                    t.pts, t.acc, t.length = pts, acc, acc[-1]
                    t.turn, t.junction, t.arm_in, t.exit, t.src = turn, J, a["index"], tout, tin
                    # Speed from the tightest point of the path: about 0.25 g sideways, as drivers take
                    # town corners (at least 9 km/h).
                    kmax = 0.0
                    for x, y, z in zip(pts, pts[1:], pts[2:]):
                        u, w = (y - x).xy, (z - y).xy
                        if u.length > 1e-6 and w.length > 1e-6:
                            kmax = max(kmax, abs(u.angle_signed(w, 0.0)) / ((u.length + w.length) / 2))
                    t.vmax = min(tin.vmax, max(2.5, math.sqrt(TURN_ACC / kmax))) if kmax > 1e-4 else tin.vmax
                    # turning across the oncoming lanes: give way to the opposite arm (it has green too)
                    t.yield_to = a["opposite"] if (turn != "S" and not near and J.signals) else None
                    tin.turns.append(t)
    # Turning across: where along its path the car is clear of the oncoming paths (its centre more
    # than a car's half width plus a lane's half width from them).
    for t in tracks:
        if t.kind != "turn" or t.yield_to is None:
            continue
        opp = [p for u in tracks if u.kind == "turn" and u.junction is t.junction and u.arm_in == t.yield_to
               for p in u.pts]
        t.clear = 0.0
        for p, s in zip(t.pts, t.acc):
            if any((p - q).length < 2.7 for q in opp):
                t.clear = s
    # Where paths through a junction cut across bikes': a turning car lets the bikes riding on (on or
    # round towards the kerb) go first; a bike turning across the road waits for the cars.
    def across(t):
        rhs = t.src.road.traffic_road.drive == 'RIGHT' if t.src is not None else True
        return t.turn != "S" and (t.turn == "R") != rhs
    turns = [t for t in tracks if t.kind == "turn" and t.junction is not None and not t.junction.ring]
    for t in turns:
        if t.bike and not across(t):
            continue
        for u in turns:
            if u is t or u.junction is not t.junction:
                continue
            if t.bike:
                if u.bike:
                    continue                             # the bike across waits for every car path it cuts
            elif not u.bike or across(u) or u.arm_in != t.arm_in or u.turn == t.turn:
                continue                                 # a car waits for the bikes riding on beside it
            hit = _paths_cross(t, u)
            if hit is not None:
                t.bike_conf.append((u, hit[0], hit[1]))
    # A roundabout's cycle lane: cars coming in and going out cross it, and give way to the bikes on
    # it (at each place they cross); a bike does not ride into a car still standing across it.
    for t in tracks:
        if t.kind != "turn" or not t.band:
            continue
        for u in tracks:
            if u.kind != "turn" or u.junction is not t.junction or u.bike or u.tram:
                continue
            for hu, ht in _paths_cross_all(u, t):
                u.bike_conf.append((t, hu, ht))
                t.occ_conf.append((u, ht, hu))
    # Trams on their own track: whoever's path cuts across a tram's lets the tram go first (at a
    # junction: the cars and bikes turning across from the same arm; at a roundabout: all of them, the
    # ring gives way to trams, crossing the island or coming round with them), and
    # a tram does not run into anyone already standing on its way.
    for T in tracks:
        if T.kind != "turn" or not T.tram:
            continue
        J = T.junction
        for u in tracks:
            if u.kind != "turn" or u.junction is not J or u.tram:
                continue
            hit = _paths_cross(u, T, 2.9)
            if hit is None:
                continue
            if J.ring or u.arm_in == T.arm_in:
                u.bike_conf.append((T, hit[0], hit[1]))
            T.occ_conf.append((u, hit[1], hit[0]))
        if J.ring and T.ring_in is None:
            # Two tram lines crossing on the island: the later one gives way.
            for u in tracks:
                if (u.kind != "turn" or u.junction is not J or not u.tram or u.ring_in is not None
                        or u.id <= T.id or u.arm_in == T.arm_in):
                    continue
                hit = _paths_cross(u, T, 2.9)
                there = _paths_cross(T, u, 2.9)
                if hit is not None and there is not None:
                    u.bike_conf.append((T, hit[0], hit[1]))
                    T.occ_conf.append((u, there[0], there[1]))
    return tracks


def _tram_turns(J, tracks, tram_in, tram_out):
    """Trams through a junction: straight on from each arm's tram track to the one across."""
    for a in J.arms:
        for tin in tram_in.get((id(J), a["index"]), []):
            p0, d0 = tin.pos(tin.length)
            best = None
            for b in J.arms:
                if b is a:
                    continue
                for tout in tram_out.get((id(J), b["index"]), []):
                    p3, d3 = tout.pos(0.0)
                    ang = math.atan2(d0.x * d3.y - d0.y * d3.x, d0.dot(d3))
                    side = (p3 - p0).xy.cross(d0.xy)       # (how far to one side it lands)
                    if abs(ang) < 0.6 and (best is None or abs(side) < abs(best[0])):
                        best = (side, tout, p3, d3)
            if best is None:
                continue
            _, tout, p3, d3 = best
            pts = _quintic(p0, d0, p3, d3)
            acc = [0.0]
            for x, y in zip(pts, pts[1:]):
                acc.append(acc[-1] + (y - x).length)
            t = _new_track(tracks, "turn")
            t.pts, t.acc, t.length = pts, acc, acc[-1]
            t.turn, t.junction, t.arm_in, t.exit, t.src = "S", J, a["index"], tout, tin
            t.tram = True
            t.vmax = _path_vmax(pts, tin.vmax)
            tin.turns.append(t)


def _paths_cross_all(t, u, near=1.6):
    """Every place two paths cross (or come within near of each other): [(s along t, s along u)],
    one for each stretch where they are near."""
    out = []
    inside = False
    for i in range(0, len(t.pts), 2):
        p = t.pts[i]
        hit = None
        for j in range(0, len(u.pts), 2):
            if (p - u.pts[j]).xy.length < near:
                hit = (t.acc[i], u.acc[j])
                break
        if hit is not None and not inside:
            out.append(hit)
        inside = hit is not None
    return out


def _paths_cross(t, u, near=1.6):
    """Where two turn paths first cross (or come within near of each other, about a bike's and a car's
    half width): (s along t, s along u), or None."""
    best = None
    for i in range(0, len(t.pts), 2):
        p = t.pts[i]
        for j in range(0, len(u.pts), 2):
            if (p - u.pts[j]).xy.length < near:
                if best is None or t.acc[i] < best[0]:
                    best = (t.acc[i], u.acc[j])
                break
    return best


def _bike_turns(J, tracks, bike_in, bike_out):
    """Bikes through a junction: from each arm's cycle lane on to the cycle lane of the arm across, or
    round the corner towards the kerb; across the traffic only where there is no way on."""
    for a in J.arms:
        for tin in bike_in.get((id(J), a["index"]), []):
            p0, d0 = tin.pos(tin.length)
            rhs = tin.road.traffic_road.drive == 'RIGHT'
            options = []
            for b in J.arms:
                if b is a:
                    continue
                for tout in bike_out.get((id(J), b["index"]), []):
                    p3, d3 = tout.pos(0.0)
                    ang = math.atan2(d0.x * d3.y - d0.y * d3.x, d0.dot(d3))
                    if abs(ang) > 2.6:
                        continue
                    # the lane on the same side of the road as the bike (a one-way road has two)
                    side_in = (p0 - a["p"]).xy.cross(d0.xy)
                    side_out = (p3 - b["p"]).xy.cross(d3.xy)
                    if side_in * side_out < 0:
                        continue
                    turn = "S" if abs(ang) < 0.6 else ("L" if ang > 0 else "R")
                    options.append((turn, tout, p3, d3))
            has_s = any(o[0] == "S" for o in options)
            for turn, tout, p3, d3 in options:
                near = (turn == "R") == rhs
                if turn != "S" and not near and has_s:
                    continue                                 # left across the traffic: not here
                pts = _quintic(p0, d0, p3, d3)
                acc = [0.0]
                for x, y in zip(pts, pts[1:]):
                    acc.append(acc[-1] + (y - x).length)
                t = _new_track(tracks, "turn")
                t.pts, t.acc, t.length = pts, acc, acc[-1]
                t.turn, t.junction, t.arm_in, t.exit, t.src = turn, J, a["index"], tout, tin
                t.bike = True
                t.vmax = _path_vmax(pts, tin.vmax)
                t.yield_to = a["opposite"] if (turn != "S" and not near and J.signals) else None
                tin.turns.append(t)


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
             "turns": [x.id for x in t.turns], "exit": t.exit.id if t.exit is not None else -1,
             "bike": int(t.bike)}
        if t.kind == "lane":
            rr = t.road.traffic_road
            d.update(line=line_of(t.line), a=t.a, b=t.b, d=t.d, k=t.k, off=t.off,
                     flow=rr.bikes if t.bike else (0.0 if t.tram and tram_middle(rr) else rr.flow), bus_flow=rr.buses / 60.0 if t.bus else 0.0,
                     tram_flow=rr.trams / 60.0 if t.tram else 0.0,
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
                elif kind == "bus":
                    stops.append({"ss": ss, "kind": 5, "dwell": what})
                elif kind == "tram":
                    stops.append({"ss": ss, "kind": 6, "dwell": what})
                elif kind == "jsignal":
                    _J, g, n = what[0].__defaults__
                    stops.append({"ss": ss, "kind": 2, "junction": jidx[id(what[1])], "arm": what[2], "n": n, "g": g})
                else:
                    stops.append({"ss": ss, "kind": 3, "junction": jidx[id(what[0])], "arm": what[1]})
            d["stops"] = stops
        else:
            d.update(turn=t.turn, junction=jidx[id(t.junction)], arm_in=t.arm_in,
                     yield_to=t.yield_to if t.yield_to is not None else -1, pts=flat(t.pts), acc=t.acc,
                     clear=t.clear if t.clear is not None else -1.0)
            if t.ring_in is not None:
                d.update(ring_in=t.ring_in, ring_out=t.ring_out, ring_x0=t.ring_x0)
                if t.band:
                    d.update(ring_r=t.junction.rb, ring_band=1)
            d["src"] = t.src.id if t.src is not None else -1
            d["bike_conf"] = [x for u, sc, sb in t.bike_conf for x in (u.id, sc, sb)]
            d["occ_conf"] = [x for u, sc, sb in t.occ_conf for x in (u.id, sc, sb)]
        td.append(d)
    jd = []
    for J in juncs:
        jp = J.jp
        n = len(J.arms)
        jd.append({"signals": int(J.signals), "left": jp.left, "right": jp.right, "green": jp.green,
                   "arrow": jp.arrow, "walk": jp.walk, "offset": jp.offset,
                   "group_of": [J.group_of.get(i, 0) for i in range(n)],
                   "opposite": [a["opposite"] if a["opposite"] is not None else -1 for a in J.arms],
                   "keys": [kid(("j", id(J), i)) for i in range(n)],
                   "at": flat([J.at]), "R": J.R, "arm_u": flat([a["u"] for a in J.arms]),
                   "arm_p": flat([a["p"] for a in J.arms]),
                   "arm_half": [half_width(a["road"].traffic_road) for a in J.arms],
                   "arm_side": [a["side"] for a in J.arms],
                   "ring": int(J.ring), "ring_r": J.rc, "ring_dir": J.dir,
                   "ring_corners": flat([p for c in J.corners for p in c]),
                   "ring_corner_n": [len(c) for c in J.corners]})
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
        # the tram platforms: who comes to them over which zebra, and the trams that stop beside them
        plats = []
        tidx = {id(t): i for i, t in enumerate(tracks)}
        secs, _gap = tram_sections()
        for w in peds.walks:
            r = w.road.traffic_road
            if not tram_middle(r):
                continue
            hl = TRAM_TYPE[1] / 2 + 1.0
            for st, xs in zip(tram_stops(r), platform_zebras(r)):
                xs = along(w.road.name, xs)
                if xs is None:
                    continue
                if not (w.a + 1.0 < xs < w.b - 1.0):
                    continue
                xi = [xref(key, ref, arm, road_of(w.road)) for s_c, key, ref, arm in w.crossings if abs(s_c - xs) < 0.01]
                tr = [t for t in tracks if t.kind == "lane" and t.tram and t.road == w.road and
                      (t.off > 0) == (w.side > 0) and t.a < st.s < t.b]
                if not xi or not tr:
                    continue
                t = tr[0]
                plats.append({"line": line_of(w.line), "side": w.side, "pav": w.id, "xref": xi[0],
                              "track": tidx[id(t)], "s0": st.s - hl, "s1": st.s + hl, "xs": xs,
                              "lat_in": TRAM_BED, "lat_out": median_half(r), "z": 0.26,
                              "mid_s": st.s - t.a if t.d > 0 else t.b - st.s,
                              "doors": [st.s + cx for cx, sl in secs]})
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
        pd = {"fps": peds.fps, "xrefs": xrefs, "pavs": pavs, "wlines": wls, "ends": ends, "platforms": plats,
              "ground": ground_buffers(scene),
              "types": [{"speed": ty["speed"], "n": ty["n"], "idle": int(ty["idle"] is not None),
                         "idle_n": ty["idle_n"], "idle_step": ty["idle_step"], "prog": ty["prog"],
                         "together": ty["together"]} for ty in peds.types]}
    return {"fps": scene.render.fps / scene.render.fps_base, "f0": scene.frame_start, "f1": scene.frame_end,
            "consts": {"ACC": ACC, "DEC": DEC, "GAP0": GAP0, "HEADWAY": HEADWAY, "AMBER": AMBER,
                       "ALL_RED": ALL_RED, "PED_CLEAR": PED_CLEAR, "LC_SIGNAL": LC_SIGNAL, "LC_MOVE": LC_MOVE,
                       "BLINK": BLINK, "ZEBRA": ZEBRA, "APPROACH": APPROACH},
            "car_weights": [ty[7] for ty in sim_types(scene)], "car_L": [ty[1] for ty in sim_types(scene)],
            "car_W": [ty[2] for ty in sim_types(scene)], "bike_kind": len(sim_types(scene)) - 3,
            "bus_kind": len(sim_types(scene)) - 2, "tram_kind": len(sim_types(scene)) - 1,
            "n_colours": len(COLOURS),
            "lines": lines, "tracks": td, "juncs": jd, "peds": pd, "n_keys": len(keys)}


def _native():
    """The traffic simulation, in C++ (built into BlenderViz)."""
    import _viz_traffic
    return _viz_traffic


def simulate(scene, tracks, juncs, rng, peds=None):
    """Drive the cars (and the walkers, in peds), in C++; returns every car with its frames:
    (frame, x, y, z, yaw, brake, ind_l, ind_r, track)."""
    native = _native()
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
    types = sim_types(scene)
    for cid, ti, ci, frames in cars:
        c = Car()
        c.id = cid
        typ = types[ti]
        c.kind, c.L, c.W = typ[0], typ[1], typ[2]
        c.colour = COLOURS[ci]
        c.frames = frames
        c.track = tracks[frames[-1][8]]
        out.append(c)
    return out


# ---------------------------------------------------------------- pedestrians

class Walk:
    """One side of a road stretch: the pavement people walk along."""
    __slots__ = ("road", "line", "a", "b", "side", "half", "pw", "kerb", "cyclic", "end_a", "end_b", "crossings",
                 "other", "id")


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
                for ci, cr in enumerate(road_crossings(r)):
                    if a + 1.0 < cr.s < b - 1.0:
                        w.crossings.append((cr.s, ("c", curve.name, ci), cr, None))
                for J, s_at, sg in ((ea, a, 1), (eb, b, -1)):
                    if J is not None and J.signals and J.jp.walk > 0:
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


class Ped:
    __slots__ = ("id", "typ", "walk", "s", "dir", "u", "v", "walked", "path", "acc", "ps", "wait", "key", "then",
                 "standing", "t_stand", "frames", "on_road", "face", "gone", "ut", "vb", "slot", "goal")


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


class PedSim:
    """The walkers of a scene for the simulation: pavements, walk lines, where pavements meet at
    junction corners, the people types and their random numbers. The C++ simulation walks them:
    people on the pavements cross at zebras, wait at the kerb for the green man (or, at a zebra
    without lights, until the cars have stopped or are far enough off); afterwards `done` holds
    every person with their frames."""

    def __init__(self, scene, roads, juncs, walks, ends, types, rng, fps, lines=()):
        self.rng_state = rng.getstate()
        self.walks, self.ends, self.types, self.rng, self.fps = walks, ends, types, rng, fps
        self.lines = list(lines)
        self.peds, self.done = [], []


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


def _seg_boxes(line):
    """The box of each piece of a centre line, in plan: (low x, low y, high x, high y)."""
    import numpy as np
    p = np.array([(v.x, v.y) for v in line.P])
    return np.hstack((np.minimum(p[:-1], p[1:]), np.maximum(p[:-1], p[1:])))


def _seg_hits(la, lb):
    """Where two centre lines cross: [(s on la, s on lb, sin of the angle)]."""
    import numpy as np
    out = []
    A, B = _seg_boxes(la), _seg_boxes(lb)
    B_lo, B_hi = B[:, :2].min(axis=0), B[:, 2:].max(axis=0)
    near = np.nonzero(((A[:, :2] <= B_hi) & (A[:, 2:] >= B_lo)).all(axis=1))[0]
    for i in near.tolist():
        a0, a1 = la.P[i], la.P[i + 1]
        for j in np.nonzero(((B[:, :2] <= A[i, 2:]) & (B[:, 2:] >= A[i, :2])).all(axis=1))[0].tolist():
            b0, b1 = lb.P[j], lb.P[j + 1]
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
                s_r = along(curve.name, s_r)
                # (a closed road's first junction is also at the end of its last stretch)
                near = [(lo + x, hi + x, J) for lo, hi, J in cuts.get(curve.name, ())
                        for x in ((0.0, line.length) if line.cyclic else (0.0,))]
                if any(lo + 0.5 <= s_r <= hi - 0.5 for lo, hi, J in near):
                    continue                             # inside a junction: not here
                # on a junction's own zebra: the junction's lights decide
                jx = None
                for lo, hi, J in near:
                    if not J.signals or J.jp.walk <= 0:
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
        bm, parts = bmesh.new(), []
        for cx in cxs:
            r = cx["road"].traffic_road
            line, s_r, zh = cx["line"], cx["s_road"], cx["zh"]
            half = half_width(r)
            for d in ((1,) if r.one_way else (1, -1)):
                sl = s_r - zh - STOP_BACK - 0.4 if d > 0 else s_r + zh + STOP_BACK + 0.4
                p, t, n = line.at(sl)
                fwd = t * d
                right = -n * d if r.drive == 'RIGHT' else n * d
                _put_signal(scene, bm, parts, r, p + right * (half + 0.45) + Z * (r.kerb if r.pavement > 0 else 0.0),
                            -fwd, -right, with_walk=False)
            wl = cx["walk"]
            for d, s_at in ((1, cx["in"] - 0.4), (-1, cx["out"] + 0.4)):
                p, t, n = wl.line.at(s_at)
                across = t * d
                side = Vector((across.y, -across.x, 0.0))          # the walker's right
                base = p + side * (wl.width / 2 + 0.25)
                if detailed(scene):
                    parts.append(("walk", (0, 0, 0, 0), base, across))
                    continue
                _box(bm, base + Z * 1.3, (across, across.cross(Z), Z), (0.09, 0.09, 2.6), 0)
                ph = base + Z * 2.3 + across * 0.12
                _box(bm, ph, (across, across.cross(Z), Z), (0.16, 0.26, 0.5), 1)
                for i, mat in enumerate((5, 6)):      # seen by the people waiting across the road
                    _quad(bm, ph + across * 0.082 + Z * (0.11 - 0.22 * i), across.cross(Z), Z, 0.18, 0.18, mat)
        tag = lo.name
        _signal_object(tag, "Signals", bm, lambda tt, lp=lp: light_state(lp, tt), scene, parts)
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
    col = _part("Traffic People")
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
        x, y, z, yaw, standing, frame, vis = _native_keys(fr, (5, 6), scene)
        _keys_flat(ob, [("location", 0, x, False), ("location", 1, y, False), ("location", 2, z, False),
                        ("rotation_euler", 2, yaw, False),
                        (_input_path("Person", ids["Standing"]), 0, standing, True),
                        (_input_path("Person", ids["Frame"]), 0, frame, True),
                        ("hide_render", 0, vis, True), ("hide_viewport", 0, vis, True)])
    col["traffic_people"] = len(peds)
    return col


def _add_beams(scene, col, ob, front, width, vis):
    """The light of a vehicle's headlamps on the road: one spot in the middle of its front."""
    la = night_light("Traffic Headlight Beam", 'SPOT', 900.0, (1.0, 0.93, 0.82), spot_size=1.05,
                     spot_blend=0.85, shadow_soft_size=0.25, use_shadow=False)
    lo = bpy.data.objects.new(ob.name + " beam", la)
    col.objects.link(lo)
    lo.parent = ob
    lo.location = (front + 0.05, 0.0, 0.72)
    lo.rotation_euler = (math.radians(84.0), 0.0, math.radians(-90.0))
    lo.scale = (1.0, 0.45, 1.0)                      # wide and low
    lo["traffic_kind"] = "Car"
    _keys_flat(lo, [("hide_render", 0, vis, True), ("hide_viewport", 0, vis, True)])


def build_cars(scene, tracks, juncs, seed, lights, walks=None, ends=None, lines=()):
    col = _part("Traffic Cars")
    for o in list(col.objects):
        act = o.animation_data.action if o.animation_data else None
        bpy.data.objects.remove(o)
        if act is not None and act.users == 0:
            bpy.data.actions.remove(act)
    rng = random.Random(seed * 7919 + 17)
    try:
        import viz_traffic_models as VM
        VM.ensure_loaded(scene)
    except ImportError:
        VM = None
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
    build_tram_warnings(scene, tracks, juncs, cars)
    t2 = time.time()
    LAST["timing"] = {"simulate": round(t1 - t0, 2), "people objects": round(t2 - t1, 2)}
    LAST["peds"] = peds
    LAST["walks"] = walks
    for c in cars:
        if c.kind.startswith("model:"):
            ob = VM.new_car(scene, "car %03d" % c.id, c.kind)
            # Each car its own shade of its paint: a little lighter or darker, a little warmer or cooler.
            jr = random.Random(seed * 131 + c.id)
            k = jr.uniform(0.8, 1.2)
            ob["viz_paint"] = tuple(min(1.0, v * k * jr.uniform(0.93, 1.07)) for v in c.colour) + (1.0,)
            ob["viz_paint_on"] = 1.0 if scene.viz_car_models_paint else 0.0
        elif c.kind == "bike":
            ob = bpy.data.objects.new("bike %03d" % c.id, bike_model_mesh(scene))
        elif c.kind == "bus":
            ob = bpy.data.objects.new("bus %03d" % c.id, bus_mesh(scene))
        elif c.kind == "tram":
            layout = tram_layout(scene)
            if layout is not None:
                _build_tram(scene, col, c, lights, layout)  # bending at its joints
                continue
            ob = bpy.data.objects.new("tram %03d" % c.id, tram_mesh(scene))
        else:
            ob = bpy.data.objects.new("car %03d" % c.id, car_mesh(c.kind))
        col.objects.link(ob)
        ob.color = (*(scene.traffic_bus_colour if c.kind == "bus" else
                      scene.traffic_tram_colour if c.kind == "tram" else c.colour), 1.0)
        ob["traffic_kind"] = "Car"
        ob["lights"] = 1.0 if lights else 0.0
        for k in ("brake", "ind_l", "ind_r"):
            ob[k] = 0.0
        fr = c.frames
        ob.location = fr[0][1:4]
        ob.rotation_euler = (0, 0, fr[0][4])
        x, y, z, yaw, brake, ind_l, ind_r, vis = _native_keys(fr, (5, 6, 7), scene)
        _keys_flat(ob, [("location", 0, x, False), ("location", 1, y, False), ("location", 2, z, False),
                        ("rotation_euler", 2, yaw, False), ('["brake"]', 0, brake, True),
                        ('["ind_l"]', 0, ind_l, True), ('["ind_r"]', 0, ind_r, True),
                        ("hide_render", 0, vis, True), ("hide_viewport", 0, vis, True)])
        if lights and scene.traffic_beams and c.kind != "bike":
            _add_beams(scene, col, ob, c.L / 2, c.W, vis)
        if c.kind.startswith("model:"):
            g = ob.modifiers["Car Model"].node_group
            spin, steer, roll, pitch = _native().wheel_keys(fr, g.get("radius", 0.33), g.get("wheelbase", 2.8),
                                                            fps, getattr(scene, "viz_car_lean", 1.0))
            path = 'modifiers["Car Model"].properties.inputs.%s.value'
            chans = [(path % g["spin"], 0, spin, False), (path % g["steer"], 0, steer, False)]
            if g.get("roll") is not None:
                chans += [(path % g["roll"], 0, roll, False), (path % g["pitch"], 0, pitch, False)]
            _keys_flat(ob, chans)
    col["traffic_cars"] = len(cars)
    LAST.setdefault("timing", {})["car objects"] = round(time.time() - t2, 2)
    LAST["cars"] = cars
    LAST["tracks"] = tracks
    return col, cars


def _build_tram(scene, col, c, lights, layout):
    """A tram that bends: one object a section, each keyed along the track (the front cab is "tram N")."""
    secs, meshes = layout
    for i, (me, fr) in enumerate(zip(meshes, tram_section_frames(c.frames, secs))):
        last = i == len(secs) - 1
        ob = bpy.data.objects.new("tram %03d" % c.id if last else "tram %03d.%d" % (c.id, i + 1), me)
        col.objects.link(ob)
        ob.color = (*scene.traffic_tram_colour, 1.0)
        ob["traffic_kind"] = "Car"
        ob["lights"] = 1.0 if lights else 0.0
        for k in ("brake", "ind_l", "ind_r"):
            ob[k] = 0.0
        ob.location = fr[0][1:4]
        ob.rotation_euler = (0, 0, fr[0][4])
        x, y, z, yaw, brake, ind_l, ind_r, vis = _native_keys(fr, (5, 6, 7), scene)
        _keys_flat(ob, [("location", 0, x, False), ("location", 1, y, False), ("location", 2, z, False),
                        ("rotation_euler", 2, yaw, False), ('["brake"]', 0, brake, True),
                        ('["ind_l"]', 0, ind_l, True), ('["ind_r"]', 0, ind_r, True),
                        ("hide_render", 0, vis, True), ("hide_viewport", 0, vis, True)])
        if last and lights and scene.traffic_beams:
            _add_beams(scene, col, ob, secs[i][1] / 2, c.W, vis)


JUNCTION_GAP = 6.0              # junctions nearer than this are the same one


def _junction_near(scene, p):
    return next((o for o in _junction_objects(scene)
                 if (p.xy - o.matrix_world.translation.xy).length < JUNCTION_GAP), None)


def _no_junctions(scene):
    """Where the user removed a junction: none is made there by itself again."""
    v = list(scene.get("traffic_no_junctions", ()))
    return [Vector(v[i:i + 2]) for i in range(0, len(v) - 1, 2)]


def _set_no_junctions(scene, pts):
    if pts:
        scene["traffic_no_junctions"] = [float(x) for p in pts for x in (p[0], p[1])]
    elif "traffic_no_junctions" in scene:
        del scene["traffic_no_junctions"]


def auto_junctions(scene):
    """A junction wherever two car lines cross, or one ends on another (unless one is there)."""
    roads = []
    for c in _roads(scene):
        try:
            roads.append((c, Line(c)))
        except Exception:
            pass
    have = [o.matrix_world.translation.copy() for o in _junction_objects(scene)] + _no_junctions(scene)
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
                if any((p.xy - h.xy).length < JUNCTION_GAP for h in have):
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


def _keep_beside(ob, road, at, signs):
    """Remember that a walk line of a ready street runs beside the road (or through the zebras of the
    junction when `road` is None), so that it moves out when the road gets wider. `signs`: per point,
    which way x and y go."""
    ob["traffic_beside"] = [float(v) for s in signs for v in s]
    ob["traffic_beside_at"] = float(at)
    if road is not None:
        ob["traffic_beside_road"] = road


def follow_roads(scene, juncs):
    """Move the walk lines of the ready streets along with the width of their roads."""
    for ob in scene.objects:
        signs = ob.get("traffic_beside")
        if signs is None or ob.type != 'CURVE' or not ob.traffic_walk.enabled or ob.mode == 'EDIT':
            continue
        points = [q for sp in ob.data.splines if sp.type == 'POLY' for q in sp.points]
        if len(points) * 2 != len(signs):          # drawn differently since: it is the user's line now
            continue
        if "traffic_beside_road" in ob:
            road = ob["traffic_beside_road"]
            if road is None or not road.traffic_road.enabled:
                continue
            at = half_width(road.traffic_road) + 2.0
        else:
            m = ob.matrix_world
            mid = sum((m @ q.co.xyz for q in points), Vector()) / len(points)
            J = min(juncs, key=lambda J: (J.at.to_2d() - mid.to_2d()).length, default=None)
            if J is None or J.R <= 0.0 or (J.at.to_2d() - mid.to_2d()).length > 80.0:
                continue
            at = J.R + 1.5
        by = at - ob["traffic_beside_at"]
        if abs(by) < 1e-4:
            continue
        for i, q in enumerate(points):
            q.co.x += signs[2 * i] * by
            q.co.y += signs[2 * i + 1] * by
        ob["traffic_beside_at"] = at
        ob.data.update_tag()
        bpy.context.view_layer.update()


def rebuild_all(scene=None):
    """Build every road, junction, light and car of the scene again."""
    global _BUSY
    if _BUSY:
        return None
    scene = scene or bpy.context.scene
    _BUSY = True
    _SCENE[0] = scene
    try:
        if scene.traffic_auto_junctions:
            auto_junctions(scene)
        roads, juncs, cuts = layout(scene)
        follow_roads(scene, juncs)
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
        keep |= build_bus_stops(scene, roads)
        keep |= build_street_lamps(scene, roads, cuts)
        tracks = make_tracks(roads, juncs, cuts)
        keep |= build_tram_rails(tracks)
        keep |= build_bike_crossings(juncs, tracks)
        keep |= build_tram_wires(tracks)
        _clear_owned(keep)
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
        _SCENE[0] = None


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


def _tell_splines(op, obs):
    several = [o.name for o in obs if o.type == 'CURVE' and len(o.data.splines) > 1]
    if several:
        op.report({'WARNING'}, "Only the first line of %s is used: separate the others" % ", ".join(several))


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
        _tell_splines(self, context.selected_objects)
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


class TRAFFIC_OT_add_bus_stop(bpy.types.Operator):
    """Add a bus stop (a shelter on each side) where the 3D cursor is; buses on the route stand there"""
    bl_idname = "traffic.add_bus_stop"
    bl_label = "Add Bus Stop at Cursor"
    bl_options = {'REGISTER', 'UNDO'}
    tram: BoolProperty(name="Tram Stop", default=False)

    @classmethod
    def poll(cls, context):
        c = _road_curve(context)
        return c is not None and c.traffic_road.enabled

    def execute(self, context):
        global _BUSY
        curve = _road_curve(context)
        line = Line(curve)
        s, _ = line.nearest(context.scene.cursor.location)
        s = min(max(s, 15.0), max(15.0, line.length - 15.0))
        _BUSY = True
        try:
            if self.tram:
                curve.traffic_road.tram = True
                curve.traffic_road.tram_stops.add().s = s
            else:
                curve.traffic_road.bus = True
                curve.traffic_road.bus_stops.add().s = s
        finally:
            _BUSY = False
        rebuild_all(context.scene)
        return {'FINISHED'}


class TRAFFIC_OT_remove_bus_stop(bpy.types.Operator):
    """Remove this bus stop"""
    bl_idname = "traffic.remove_bus_stop"
    bl_label = "Remove Bus Stop"
    bl_options = {'REGISTER', 'UNDO'}
    index: IntProperty()
    tram: BoolProperty(default=False)

    def execute(self, context):
        curve = _road_curve(context)
        if curve is None:
            return {'CANCELLED'}
        (curve.traffic_road.tram_stops if self.tram else curve.traffic_road.bus_stops).remove(self.index)
        rebuild_all(context.scene)
        return {'FINISHED'}


def add_junction(context, at):
    global _BUSY
    scene = context.scene
    p = junction_point(scene, at)
    if p is None:
        return None
    _set_no_junctions(scene, [q for q in _no_junctions(scene) if (p.xy - q).length >= JUNCTION_GAP])
    ob = _junction_near(scene, p)
    if ob is not None:                          # there is one already
        rebuild_all(scene)
        return ob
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
        ob, scene = _junction(context), context.scene
        _set_no_junctions(scene, _no_junctions(scene) + [ob.matrix_world.translation.xy])
        bpy.data.objects.remove(ob)
        rebuild_all(scene)
        return {'FINISHED'}


def add_people(context, count=6, report=None):
    """Bake walkers (and a waiting motion) for a few people from the people folders, for the streets."""
    import viz_people_browser as B
    import viz_people_paths as PP
    import viz_people_places as PL
    import viz_people_retarget as RT
    motions = RT.find_motions()
    have = {w.get("people_person") for w in PP.walker_types()}
    people = [e for e in B.own_people() or B.people()
              if e["kind"] == "rigged" and e["format"] != "max" and e["key"] not in have]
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
        waits = PL.motions_of(e, "STAND", motions, woman)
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
            self.report({'ERROR'}, "No rigged people found in this file or the people folders")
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
        _tell_splines(self, context.selected_objects)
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
        _tell_splines(self, context.selected_objects)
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
    and one zebra), CROSSROADS (two roads crossing, with lights), TEE (one road ending on another) or
    ROUNDABOUT (two roads crossing at a roundabout, people on the pavements)."""
    global _BUSY
    scene = context.scene
    made = []
    _BUSY = True
    try:
        if not _roads(scene) and not scene.is_property_set("traffic_street_style"):
            scene.traffic_street_style = 'DETAILED'        # the first street of a scene; older ones stay as they are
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
                _keep_beside(ob, car, e, [(0.0, 1.0 if y > 0.0 else -1.0) for _x, y in pts])
                made.append(ob)
        else:
            a = _line_curve("Road A", [(-100, 0), (100, 0)], at)
            b = _line_curve("Road B", [(0, -100), (0, 0 if kind == 'TEE' else 100)], at)
            for ob in (a, b):
                r = ob.traffic_road
                r.enabled = True
                r.pavement = 3.0 if kind == 'ROUNDABOUT' else 0.0
                r.people = 4.0 if kind == 'ROUNDABOUT' else 0.0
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
    if kind == 'ROUNDABOUT':
        if J is not None:
            _BUSY = True
            try:
                J.ob.traffic_junction.kind = 'ROUNDABOUT'
            finally:
                _BUSY = False
            made.append(J.ob)
        rebuild_all(scene)
        return made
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
            _keep_beside(ob, None, d, [(x / d if abs(x) == d else 0.0, y / d if abs(y) == d else 0.0)
                                       for x, y in pts])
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
        ('TEE', "T-Junction", "A road ending on another, with lights and zebras"),
        ('ROUNDABOUT', "Roundabout", "Two roads crossing at a roundabout, with pavements")))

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
        try:
            import viz_traffic_models as VM
            VM.draw(lay, context)
        except ImportError:
            pass
        cars = _part("Traffic Cars", False)
        peds = _part("Traffic People", False)
        box.label(text="%d cars, %d people in the scene" % (cars.get("traffic_cars", 0) if cars else 0,
                                                             peds.get("traffic_people", 0) if peds else 0))
        row = lay.row(align=True)
        row.operator("traffic.add_light", icon='LIGHT')
        row.operator("traffic.add_junction", text="Junction", icon='ADD')
        lay.prop(context.scene, "traffic_auto_junctions")
        col = lay.column(align=True)
        col.prop(context.scene, "traffic_street_style")
        col.prop(context.scene, "traffic_night", slider=True)
        col.prop(context.scene, "traffic_beams")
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
            lay.prop(j, "kind", expand=True)
            col = lay.column(align=True)
            if j.kind == 'ROUNDABOUT':
                col.prop(j, "radius")
                col.prop(j, "ring_bikes")
                col.prop(j, "tram_way")
                if j.tram_way == 'ACROSS':
                    col.prop(j, "tram_lights")
            else:
                col.prop(j, "signals")
                if j.signals:
                    col.prop(j, "green"); col.prop(j, "arrow"); col.prop(j, "walk"); col.prop(j, "offset")
                lay.prop(j, "bike_cross")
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
        col.prop(r, "bike")
        if r.bike != 'NONE':
            col.prop(r, "bike_width"); col.prop(r, "bikes")
            if r.bike == 'PATH':
                col.prop(r, "bike_strip")
            col.prop(context.scene, "traffic_bike_model")
            if context.scene.traffic_bike_model:
                col.prop(context.scene, "traffic_bike_flip")
        col = lay.column(align=True)
        col.prop(r, "speed"); col.prop(r, "flow"); col.prop(r, "lights"); col.prop(r, "seed")
        col = lay.column(align=True)
        col.prop(r, "overhead")
        col.prop(r, "lamps")
        if r.lamps:
            col.prop(r, "lamp_spacing"); col.prop(r, "lamp_height")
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
        box = lay.box()
        box.prop(r, "bus")
        if r.bus:
            box.prop(r, "buses")
            for i, st in enumerate(r.bus_stops):
                row = box.row(align=True)
                row.prop(st, "s", text="")
                row.prop(st, "dwell", text="")
                row.operator("traffic.remove_bus_stop", text="", icon='X').index = i
            box.operator("traffic.add_bus_stop", icon='ADD')
            col = box.column(align=True)
            col.prop(context.scene, "traffic_bus_model")
            col.prop(context.scene, "traffic_bus_flip")
            col.prop(context.scene, "traffic_bus_colour")
        box = lay.box()
        box.prop(r, "tram")
        if r.tram:
            box.prop(r, "trams")
            box.prop(r, "tram_place")
            if r.tram_place == 'MIDDLE':
                box.prop(r, "tram_platform")
            box.prop(r, "tram_wires")
            if r.tram_place == 'MIDDLE':
                box.prop(r, "tram_zebras")
            for i, st in enumerate(r.tram_stops):
                row = box.row(align=True)
                row.prop(st, "s", text="")
                row.prop(st, "dwell", text="")
                op = row.operator("traffic.remove_bus_stop", text="", icon='X')
                op.index, op.tram = i, True
            box.operator("traffic.add_bus_stop", text="Add Tram Stop at Cursor", icon='ADD').tram = True
            col = box.column(align=True)
            col.prop(context.scene, "traffic_tram_model")
            col.prop(context.scene, "traffic_tram_flip")
            if context.scene.traffic_tram_model:
                col.prop(context.scene, "traffic_tram_bend")
            col.prop(context.scene, "traffic_tram_colour")
        lay.label(text="%.0f m long" % curve.get("traffic_length", 0.0))
        lay.operator("traffic.remove_road", icon='TRASH')
        self.footer(context, lay)


CLASSES = (TrafficCrossing, TrafficBusStop, TrafficRoad, TrafficJunction, TrafficWalk, TrafficLight, TRAFFIC_OT_new_road,
           TRAFFIC_OT_update, TRAFFIC_OT_remove_road, TRAFFIC_OT_add_crossing, TRAFFIC_OT_remove_crossing,
           TRAFFIC_OT_add_junction, TRAFFIC_OT_remove_junction, TRAFFIC_OT_add_people, TRAFFIC_OT_car_line,
           TRAFFIC_OT_walk_line, TRAFFIC_OT_remove_line, TRAFFIC_OT_add_light, TRAFFIC_OT_remove_light, TRAFFIC_OT_add_preset,
           TRAFFIC_OT_add_bus_stop, TRAFFIC_OT_remove_bus_stop, TRAFFIC_PT_road)


def register():
    for c in CLASSES:
        bpy.utils.register_class(c)
    bpy.types.Object.traffic_road = PointerProperty(type=TrafficRoad)
    bpy.types.Object.traffic_junction = PointerProperty(type=TrafficJunction)
    bpy.types.Object.traffic_walk = PointerProperty(type=TrafficWalk)
    bpy.types.Object.traffic_light = PointerProperty(type=TrafficLight)
    bpy.types.Scene.traffic_stale = BoolProperty(
        options={'HIDDEN'}, description="A setting changed and the traffic is not built again yet")
    bpy.app.handlers.undo_post.append(_after_undo)
    bpy.app.handlers.redo_post.append(_after_redo)
    bpy.types.Scene.traffic_auto_junctions = BoolProperty(
        name="Junctions Where Lines Cross", default=True, update=_upd,
        description="Make a junction wherever car lines cross or one ends on another")
    bpy.types.Scene.traffic_street_style = EnumProperty(
        name="Street Models", default='SIMPLE', update=_upd, items=(
            ('SIMPLE', "Simple", "Plain boxes for the traffic lights, the stops and the built-in bus"),
            ('DETAILED', "Detailed", "Round lamps with hoods and a red and a green person, signals over the road, "
                                     "glass shelters with benches and timetables, a city bus")))
    bpy.types.Scene.traffic_night = FloatProperty(
        name="Night Lights", default=0.0, min=0.0, max=1.0, subtype='FACTOR',
        description="Street lamps, shelter lamps, the inside of buses and the headlight beams (can be animated)")
    bpy.types.Scene.traffic_beams = BoolProperty(
        name="Headlight Beams", default=False, update=_upd,
        description="The headlights light up the road ahead, with Night Lights")
    bpy.types.Scene.traffic_bus_model = StringProperty(
        name="Bus Model", subtype='FILE_PATH', default="", update=_upd,
        description="A bus model of yours (.blend, .obj or .fbx) for the buses; empty: a built-in bus")
    bpy.types.Scene.traffic_bus_flip = BoolProperty(
        name="Turn Bus Round", default=False, update=_upd,
        description="The bus model drives backwards: turn it round")
    bpy.types.Scene.traffic_bus_colour = FloatVectorProperty(
        name="Bus Colour", subtype='COLOR', size=3, min=0.0, max=1.0, default=(0.85, 0.85, 0.82), update=_upd,
        description="Paint of the built-in bus")
    bpy.types.Scene.traffic_tram_model = StringProperty(
        name="Tram Model", subtype='FILE_PATH', default="", update=_upd,
        description="A tram model of yours (.blend, .obj or .fbx) for the trams; empty: a built-in tram")
    bpy.types.Scene.traffic_tram_flip = BoolProperty(
        name="Turn Tram Round", default=False, update=_upd,
        description="The tram model drives backwards: turn it round")
    bpy.types.Scene.traffic_bike_model = StringProperty(
        name="Bike Model", subtype='FILE_PATH', default="", update=_upd,
        description="A bike model of yours (.glb, .blend, .obj or .fbx) for the cyclists, a rider put on it; empty: a built-in bike")
    bpy.types.Scene.traffic_bike_flip = BoolProperty(
        name="Turn Bike Round", default=False, update=_upd,
        description="The bike model rides backwards: turn it round")
    bpy.types.Scene.traffic_tram_bend = BoolProperty(
        name="Bend at Joints", default=True, update=_upd,
        description="Cut the tram model at its joints (where it is narrower) so it bends round curves")
    bpy.types.Scene.traffic_tram_colour = FloatVectorProperty(
        name="Tram Colour", subtype='COLOR', size=3, min=0.0, max=1.0, default=(0.82, 0.82, 0.8), update=_upd,
        description="Paint of the built-in tram")


def unregister():
    bpy.app.handlers.undo_post.remove(_after_undo)
    bpy.app.handlers.redo_post.remove(_after_redo)
    del bpy.types.Scene.traffic_stale
    del bpy.types.Scene.traffic_auto_junctions
    del bpy.types.Scene.traffic_street_style
    del bpy.types.Scene.traffic_night
    del bpy.types.Scene.traffic_beams
    del bpy.types.Scene.traffic_bus_model
    del bpy.types.Scene.traffic_bus_flip
    del bpy.types.Scene.traffic_bus_colour
    del bpy.types.Scene.traffic_tram_model
    del bpy.types.Scene.traffic_tram_flip
    del bpy.types.Scene.traffic_tram_colour
    del bpy.types.Scene.traffic_tram_bend
    del bpy.types.Scene.traffic_bike_model
    del bpy.types.Scene.traffic_bike_flip
    del bpy.types.Object.traffic_light
    del bpy.types.Object.traffic_walk
    del bpy.types.Object.traffic_junction
    del bpy.types.Object.traffic_road
    for c in reversed(CLASSES):
        bpy.utils.unregister_class(c)
