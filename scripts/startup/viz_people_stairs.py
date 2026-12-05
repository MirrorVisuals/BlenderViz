"""BlenderViz people: walking up and down stairs.

Mark a staircase mesh as stairs and people on paths that cross it climb or descend it. None of
the usual people libraries has stair motions, so a stair walk is made from each person's own walk:
the upper body keeps the walk, the hips follow the slope of the stairs, and the legs are bent
(two-bone IK) so that each foot lands on a tread, one tread per step. The result is baked like
any walk, so stairs cost no more than flat ground in the viewport and in renders.

The stair walk is placed by where the person is on the stairs, not by time, so feet always land
on the treads, whatever the walking speed.
"""
import json
import math

import bpy
import numpy as np
from bpy.props import BoolProperty
from mathutils import Matrix, Vector

STAIRS_KEY = "people_stairs"
STANCE = 0.58          # share of a step cycle a foot stays on its tread
DEBUG = None           # a list to collect what the stair walk did, for tests


def is_stairs(ob):
    return ob is not None and ob.type == 'MESH' and bool(ob.get(STAIRS_KEY))


def stairs_objects(scene=None):
    sc = scene or bpy.context.scene
    return [o for o in sc.objects if is_stairs(o)]


# ---------------------------------------------------------------- measuring a staircase

def measure(ob):
    """Rise, going (tread depth), number of risers and placement of a staircase, read from the
    up-facing faces of its mesh. None when it does not look like stairs.

    The stairs' own frame: origin at the foot of the first riser (floor height, middle of the
    width), axis = the way up, side = to the right of it. Tread j (1, 2, ...) has its top at
    floor + j * rise and spans axis distance (j - 1) * going to j * going; the top landing
    starts at axis distance `top`."""
    dg = bpy.context.evaluated_depsgraph_get()
    ev = ob.evaluated_get(dg)
    me = ev.to_mesh()
    try:
        mw = ob.matrix_world
        nm = mw.to_3x3().inverted().transposed()
        faces = []
        for p in me.polygons:
            n = (nm @ p.normal)
            if n.length < 1e-9:
                continue
            n.normalize()
            if n.z > 0.95:
                faces.append((mw @ p.center, [mw @ me.vertices[v].co for v in p.vertices]))
    finally:
        ev.to_mesh_clear()
    if len(faces) < 3:
        return None
    faces.sort(key=lambda f: f[0].z)
    levels = []
    for f in faces:
        if levels and f[0].z - levels[-1][-1][0].z < 0.03:
            levels[-1].append(f)
        else:
            levels.append([f])
    if len(levels) < 3:
        return None
    lz = [sum(f[0].z for f in l) / len(l) for l in levels]
    cents = [sum((f[0] for f in l), Vector()) / len(l) for l in levels]
    ax = cents[-1] - cents[0]
    ax.z = 0.0
    if ax.length < 1e-3:
        return None
    ax.normalize()
    side = Vector((ax.y, -ax.x, 0.0))
    ext = []
    for l in levels:
        ps = [v for f in l for v in f[1]]
        a_ = [v.dot(ax) for v in ps]
        s_ = [v.dot(side) for v in ps]
        ext.append((min(a_), max(a_), min(s_), max(s_)))
    rise = float(np.median([b - a for a, b in zip(lz, lz[1:])]))
    depths = [e[1] - e[0] for e in ext]
    going = float(np.median(depths[1:-1])) if len(depths) > 2 else depths[0]
    if not (0.08 < rise < 0.3 and 0.15 < going < 0.6):
        return None
    first = 0
    if depths[0] > 1.8 * going and abs((lz[1] - lz[0]) - rise) < 0.03:
        first = 1                      # the first level is the floor the stairs stand on
        floor_z = lz[0]
    else:
        floor_z = lz[0] - rise
    c0 = ext[first][0]
    top = ext[-1][0] - c0
    width = float(np.median([e[3] - e[2] for e in ext[first:]]))
    mid = float(np.median([(e[3] + e[2]) / 2 for e in ext[first:]]))
    origin = ax * c0 + side * mid
    origin.z = floor_z
    return {"rise": rise, "going": going, "risers": len(levels) - first, "origin": tuple(origin),
            "axis": tuple(ax), "side": tuple(side), "width": width, "floor": floor_z, "top": top}


def path_intervals(curve, step=0.05):
    """Where a path curve runs over stairs: [{a, b, ca, cb, info, name}], sorted along the curve.
    a, b: distances along the curve; ca, cb: the stairs' axis distance at those points."""
    found = [(o, measure(o)) for o in stairs_objects()]
    found = [(o, i) for o, i in found if i]
    if not found:
        return []
    dg = bpy.context.evaluated_depsgraph_get()
    ev = curve.evaluated_get(dg)
    me = ev.to_mesh()
    mw = curve.matrix_world
    pts = [mw @ v.co for v in me.vertices]
    edges = [(e.vertices[0], e.vertices[1]) for e in me.edges]
    ev.to_mesh_clear()
    # walk the polyline in order (one spline), resampled every `step`
    if not pts:
        return []
    order = [edges[0][0]] + [e[1] for e in edges] if edges else [0]
    samples, s = [], 0.0
    for i, j in zip(order, order[1:]):
        p, q = pts[i], pts[j]
        seg = (q - p).length
        k = max(1, int(seg / step))
        for t in range(k):
            samples.append((s + seg * t / k, p.lerp(q, t / k)))
        s += seg
    samples.append((s, pts[order[-1]]))
    out = []
    for o, info in found:
        O, A, S = Vector(info["origin"]), Vector(info["axis"]), Vector(info["side"])
        half = info["width"] / 2 + 0.3
        g = info["going"]
        _, last = strides_plan(info["risers"])
        lo = min(-4 * g, info["top"] - 2 * g * (last + 1)) - 0.02
        hi = max(2 * g * (last + 1), info["top"] + 4 * g) + 0.02
        run = []
        for sd, P in samples + [(None, None)]:
            inside = False
            if P is not None:
                rel = P - O
                c, w = rel.dot(A), rel.dot(S)
                inside = lo <= c <= hi and abs(w) <= half
            if inside:
                run.append((sd, c))
            elif run:
                if run[-1][0] - run[0][0] > 0.3:
                    out.append({"a": run[0][0], "b": run[-1][0], "ca": run[0][1], "cb": run[-1][1],
                                "info": info, "name": o.name})
                run = []
    out.sort(key=lambda r: r["a"])
    return out


# ---------------------------------------------------------------- making a stair walk

def strides_plan(risers):
    """How a flight is walked, in strides of two treads (k counts strides from the foot of the
    flight): two lead-in strides on the floor before it (k = -2, -1), the repeating stride while
    every foot meets a step (k = 0 .. first_end - 1), and lead-out strides that end with both
    feet on the landing (k = first_end .. last). Frames in a stair-walk collection: the repeating
    stride first, then the two lead-in strides, then the lead-out strides."""
    first_end = max(1, (risers - 1) // 2)
    last = (risers + 1) // 2
    return first_end, last


def _hermite(keys, s):
    """A smooth curve through (s, value) keys, starting and ending at rest."""
    for i in range(len(keys) - 1):
        s0, p0 = keys[i]
        s1, p1 = keys[i + 1]
        if s <= s1 or i == len(keys) - 2:
            def tangent(j):
                if j == 0 or j == len(keys) - 1:
                    return 0.0
                return (keys[j + 1][1] - keys[j - 1][1]) / (keys[j + 1][0] - keys[j - 1][0])
            h = s1 - s0
            t = min(1.0, max(0.0, (s - s0) / h))
            t2, t3 = t * t, t * t * t
            return ((2 * t3 - 3 * t2 + 1) * p0 + (t3 - 2 * t2 + t) * h * tangent(i) +
                    (-2 * t3 + 3 * t2) * p1 + (t3 - t2) * h * tangent(i + 1))
    return keys[-1][1]


def _foot_target(u, off, j0, lat, up, rise, going, ankle_h, back, k=0, risers=99, heel=0.05):
    """Where a foot's ankle goes at time u (0..1) of stride k: (position, on its tread, toes
    down in degrees, landing height or None). On its tread it stands `back` behind the tread's
    front. Treads below the floor or above the landing are the floor or the landing.

    Going down, the step has two parts: the foot comes forward, low, to just past the edge of
    the step the other foot stands on; then it reaches down. While reaching, the landing height
    is returned: the foot goes as low as the straightened leg reaches from the hips, which come
    down as the standing knee bends, so the reaching leg extends while the other one bends."""
    sg = 1.0 if up else -1.0
    v = (u - off) % 1.0
    t = j0 + 2 * math.floor(u - off) + 2 * k

    def z(t):
        return sg * min(max(t, 0), risers) * rise + ankle_h

    def at(t):
        return Vector((lat, (t - 1) * going + back, z(t)))
    if v < STANCE:
        return at(t), True, 0.0, None
    s = (v - STANCE) / (1.0 - STANCE)
    a, b = at(t), at(t + 2)
    if up:
        x = min(1.0, max(0.0, (s - 0.15) / 0.85)); sx = x * x * (3 - 2 * x)
        sz = math.sin(s * math.pi / 2); clear = 0.07
        return (Vector((lat, a.y + (b.y - a.y) * sx, a.z + (b.z - a.z) * sz + clear * math.sin(math.pi * s))),
                False, 0.0, None)
    # with the toes pointing down the heel swings back: keep it clear of the edge
    ey, ez = (t + 1) * going + heel + 0.35 * ankle_h + 0.01, z(t + 1) + 0.01
    if s < 0.5:
        ys = [(0.0, a.y), (0.2, t * going + heel + 0.01), (0.5, ey)]
        zs = [(0.0, a.z), (0.2, z(t) + 0.03), (0.5, ez)]
        return Vector((lat, _hermite(ys, s), _hermite(zs, s))), False, 0.0, None
    w = (s - 0.5) / 0.5
    return Vector((lat, ey + (b.y - ey) * w, ez)), False, 18.0 * math.sin(math.pi * w), b.z


def _down_line(x, rise):
    """Hips going down, in treads below the landing, for x steps taken: they stay up while the
    moving foot comes forward and come down one tread while it reaches down."""
    n = math.floor(x)
    f = min(1.0, max(0.0, (x - n - STANCE) / (1.0 - STANCE)))
    return -rise * (1 + n + f * f * (3 - 2 * f))


def _turn_bone(pb, arm, joint_w, cur_w, want_w):
    """Rotate a pose bone about a joint so that cur_w (a point it carries) moves towards want_w."""
    inv = arm.matrix_world.inverted()
    j, c, w = inv @ joint_w, inv @ cur_w, inv @ want_w
    if (c - j).length < 1e-6 or (w - j).length < 1e-6:
        return
    r = (c - j).rotation_difference(w - j).to_matrix().to_4x4()
    pb.matrix = Matrix.Translation(j) @ r @ Matrix.Translation(-j) @ pb.matrix


def _solve_leg(arm, thigh, shin, foot, target, pole, foot_rot):
    vl = bpy.context.view_layer
    mw = arm.matrix_world
    H, K0, A0 = mw @ thigh.head, mw @ shin.head, mw @ foot.head
    a, b = (K0 - H).length, (A0 - K0).length
    D = target - H
    d = min(D.length, (a + b) * 0.999)
    d = max(d, abs(a - b) + 1e-3)
    u = D.normalized()
    ca = max(-1.0, min(1.0, (a * a + d * d - b * b) / (2 * a * d)))
    al = math.acos(ca)
    w = pole - u * pole.dot(u)
    if w.length < 1e-6:
        w = Vector((0, 1, 0)) - u * u.y
    w.normalize()
    K = H + a * (math.cos(al) * u + math.sin(al) * w)
    reach = H + u * d
    _turn_bone(thigh, arm, H, K0, K)
    vl.update()
    _turn_bone(shin, arm, mw @ shin.head, mw @ foot.head, reach)
    vl.update()
    # keep the foot flat (its stance orientation), placed where the shin put its head
    rot = (mw.to_3x3().normalized().inverted() @ foot_rot).to_4x4()
    head = arm.matrix_world.inverted() @ (mw @ foot.head)
    foot.matrix = Matrix.Translation(head) @ rot


def _heel_strikes(rel):
    """Frames where a foot stops moving forward against the hips: the start of its stance."""
    out = []
    for i in range(1, len(rel)):
        if rel[i - 1] > 0.0 >= rel[i]:
            out.append(i)
    return out


def bake_stair_cycle(context, walker, rise, going, up, risers=8):
    """The stair walk of a walker (person + walk) for a flight of this rise, going and number of
    risers, up or down. Made once and kept with the walkers. Returns the frames collection."""
    import viz_people
    import viz_people_paths as PP
    import viz_people_retarget as RT
    key = "%s|stairs|%s|%d|%d|%d" % (walker["people_walker"], "up" if up else "down",
                                     round(rise * 1000), round(going * 1000), risers)
    root = PP.walkers_root()
    for c in root.children:
        if c.get("people_stair_key") == key:
            return c
    try:
        entry = json.loads(walker["people_entry"])
        motion = json.loads(walker["people_motion_def"])
    except Exception:
        raise ValueError("%s was made before stairs; make it again" % walker.name)
    sc = context.scene
    fps = sc.render.fps / sc.render.fps_base
    vl = context.view_layer
    keep_frame = sc.frame_current
    with PP.posed_person(context, entry, motion) as (objs, arm, act, body):
        rm = RT.rig_map(arm)
        legs = {}
        for side in ("L", "R"):
            names = [rm.get((k, side)) for k in ("thigh", "shin", "foot")]
            if not all(names):
                raise ValueError("%s: no %s leg found" % (entry["key"], side))
            legs[side] = [arm.pose.bones[n] for n in names]
        hips = arm.pose.bones[rm[("hips", "")]] if ("hips", "") in rm else viz_people._bone(arm, "hip") or arm.pose.bones[0]
        spine = [arm.pose.bones[n] for n in rm.get(("spine", "chain"), [])]
        head_b = arm.pose.bones[rm[("head", "")]] if ("head", "") in rm else None
        n, speed, fwd, step = viz_people.measure_cycle(arm, act, fps)
        s = int(round(act.frame_range[0]))
        top = arm
        while top.parent is not None:
            top = top.parent
        base = top.matrix_world.copy()
        R = Matrix.Rotation(math.atan2(fwd.x, fwd.y), 4, 'Z')     # walk along +Y

        def place(offset):
            top.matrix_world = Matrix.Translation(offset) @ R @ base
            vl.update()
        place(Vector())
        mw = lambda: arm.matrix_world
        dg = context.evaluated_depsgraph_get()
        hipz, ank, rel = [], {"L": [], "R": []}, {"L": [], "R": []}
        frames = list(range(s, s + n + 1))
        hp = []
        for f in frames:
            sc.frame_set(f)
            h = mw() @ hips.head
            hp.append(h)
            for side in ("L", "R"):
                ank[side].append(mw() @ legs[side][2].head)
        for side in ("L", "R"):
            rel[side] = [(ank[side][i + 1].y - ank[side][i].y) - (hp[i + 1].y - hp[i].y) for i in range(len(frames) - 1)]
        strikes = _heel_strikes(rel["L"])
        if len(strikes) >= 2 and strikes[1] - strikes[0] > 8:
            f0, Lf = s + strikes[0], strikes[1] - strikes[0]
        else:
            f0, Lf = s, n
        sc.frame_set(f0)
        _, p0 = viz_people._world_points(body, dg)
        floor0 = float(p0[:, 2].min())
        bpy.data.meshes.remove(_)
        seg = range(f0 - s, min(f0 - s + Lf, len(frames)))
        hip_h = float(np.mean([hp[i].z for i in seg])) - floor0
        ankle_h = min(ank["L"][i].z for i in seg) - floor0
        lat = {side: float(np.mean([ank[side][i].x - hp[i].x for i in seg])) for side in ("L", "R")}
        foot_rot = {}
        for side, at_ in (("L", 0.3), ("R", 0.8)):
            sc.frame_set(f0 + int(at_ * Lf))
            foot_rot[side] = (mw() @ legs[side][2].matrix).to_3x3().normalized()
        # the foot's reach in front of and behind the ankle, from the mesh (left foot, mid-stance)
        sc.frame_set(f0 + int(0.3 * Lf))
        tmp, pm = viz_people._world_points(body, dg)
        bpy.data.meshes.remove(tmp)
        a_ = mw() @ legs["L"][2].head
        near = pm[(pm[:, 2] < floor0 + 0.06) & (np.abs(pm[:, 0] - a_.x) < 0.12) & (np.abs(pm[:, 1] - a_.y) < 0.35)]
        toe = float(near[:, 1].max() - a_.y) if len(near) else 0.18
        heel = float(a_.y - near[:, 1].min()) if len(near) else 0.06
        # going up the toes stop short of the next riser; going down the heel is at the riser behind
        back = max(0.02, going - toe - 0.015) if up else min(going - 0.02, heel + 0.35 * ankle_h + 0.02)
        if DEBUG is not None:
            DEBUG.append({"f0": f0, "Lf": Lf, "n": n, "strikes": strikes[:4], "hip_h": hip_h, "ankle_h": ankle_h,
                          "lat": lat, "floor0": floor0, "toe": toe, "heel": heel, "back": back})
        m = max(16, int(round(Lf * (1.0 if up else 0.95))))
        sg = 1.0 if up else -1.0
        slope = rise / going
        bend = 0.08 if up else 0.02
        pole = Vector((0.0, 1.0, 0.25))
        first_end, last = strides_plan(risers)
        plan = [0, -2, -1] + list(range(first_end, last + 1))
        name = "%s %s stairs %s %d" % (entry["key"][:20], motion["name"][:12], "up" if up else "down", risers)
        col = bpy.data.collections.new(name)
        root.children.link(col)
        place(Vector())
        arm_w0 = arm.matrix_world.copy()
        pts, meshes = [], []
        for k in plan:
            for i in range(m):
                u = i / m
                fw = f0 + u * Lf
                sc.frame_set(int(fw), subframe=fw - int(fw))
                h = arm_w0 @ hips.head
                yh = (back - 0.5 * going) + 2 * going * (u + k) + (0.06 if up else 0.0)
                if up:
                    line = max(0.0, min(risers * rise, (2 * going * (u + k)) * slope + rise * 0.5))
                else:
                    line = min(0.0, max(-risers * rise, _down_line(2 * (u + k), rise)))
                zh = hip_h - bend + line + 0.012 * math.cos(4 * math.pi * u)
                place(Vector((-h.x, yh - h.y, zh - h.z)))
                if not up and spine and head_b is not None:
                    # going down people hold their back upright, if anything leaning back a little
                    base_w = mw() @ spine[0].head
                    v = mw() @ head_b.head - base_w
                    want = Vector((v.x, -0.03 * v.length, 0.0))
                    want.z = math.sqrt(max(1e-6, v.length ** 2 - want.x ** 2 - want.y ** 2))
                    _turn_bone(spine[0], arm, base_w, base_w + v, base_w + want)
                    vl.update()
                for side, off, j0 in (("L", 0.0, 1), ("R", 0.5, 2)):
                    tgt, _stance, pitch, land = _foot_target(u, off, j0, lat[side], up, rise, going, ankle_h, back,
                                                             k, risers, heel)
                    th, sh, ft = legs[side]
                    if land is not None:
                        # reaching down: as low as the leg, nearly straight, reaches from the hip,
                        # but not below the step (the toes, pointing down, touch it first)
                        H = mw() @ th.head
                        leg = (mw() @ sh.head - H).length + (mw() @ ft.head - mw() @ sh.head).length
                        horiz = math.hypot(tgt.x - H.x, tgt.y - H.y)
                        zext = H.z - math.sqrt(max(0.0, (0.97 * leg) ** 2 - horiz ** 2))
                        floor_z = land + toe * math.sin(math.radians(pitch))
                        tgt = Vector((tgt.x, tgt.y, max(floor_z, min(tgt.z, zext))))
                    rot = Matrix.Rotation(-math.radians(pitch), 3, 'X') @ foot_rot[side] if pitch else foot_rot[side]
                    _solve_leg(arm, th, sh, ft, tgt, pole, rot)
                    if DEBUG is not None:
                        vl.update()
                        got = mw() @ ft.head
                        DEBUG.append({"k": k, "i": i, "side": side, "stance": _stance, "target": tuple(round(x, 3) for x in tgt),
                                      "got": tuple(round(x, 3) for x in got),
                                      "hips": tuple(round(x, 3) for x in (mw() @ hips.head))})
                vl.update()
                me, p = viz_people._world_points(body, dg)
                shift = np.array([0.0, 2 * going * (u + k), sg * 2 * rise * (u + k)], np.float32)
                p = p - shift
                me.vertices.foreach_set("co", p.ravel())
                me.update()
                me.name = "%s_%03d" % (name, len(meshes))
                pts.append(p); meshes.append(me)
        for i, me in enumerate(meshes):
            nxt = pts[(i + 1) % m] if i < m else pts[min(i + 1, len(pts) - 1)]
            vel = (nxt - pts[i]) * fps
            a = me.attributes.new("velocity", 'FLOAT_VECTOR', 'POINT'); a.data.foreach_set("vector", vel.ravel())
            col.objects.link(bpy.data.objects.new(me.name, me))
        top.matrix_world = base
    sc.frame_set(keep_frame)
    col["people_frames"] = m                          # frames in one stride
    col["people_frames_all"] = len(meshes)
    col["people_risers"] = risers
    col["people_stair_key"] = key
    col["people_up"] = up
    col["people_rise"] = rise
    col["people_going"] = going
    col["people_stride"] = 2 * going
    col["people_speed"] = 2 * going * fps / m       # along the stairs, measured flat
    col["people_person"] = walker.get("people_person", "")
    return col


def stair_cycles(context, walkers, rise, going, risers, report=None):
    """{(walker name, up): frames collection} for a flight; walkers that cannot climb are left out."""
    out = {}
    for w in walkers:
        for up in (True, False):
            try:
                out[(w.name, up)] = bake_stair_cycle(context, w, rise, going, up, risers)
            except Exception as ex:
                if report:
                    report({'WARNING'}, "%s: %s" % (w.get("people_person", w.name), ex))
                print("people stairs:", w.name, ex)
    return out


# ---------------------------------------------------------------- operator

class PEOPLE_OT_mark_stairs(bpy.types.Operator):
    """Mark the selected meshes as stairs (or unmark them): people on paths over them climb and
    descend them. Rebuild the paths afterwards"""
    bl_idname = "people.mark_stairs"
    bl_label = "Mark as Stairs"
    bl_options = {'REGISTER', 'UNDO'}

    clear: BoolProperty(name="Unmark", default=False)

    @classmethod
    def poll(cls, context):
        return any(o.type == 'MESH' for o in context.selected_objects)

    def execute(self, context):
        done = []
        for o in context.selected_objects:
            if o.type != 'MESH':
                continue
            if self.clear:
                if STAIRS_KEY in o:
                    del o[STAIRS_KEY]
                continue
            info = measure(o)
            if info is None:
                self.report({'WARNING'}, "%s does not look like stairs (no even steps found)" % o.name)
                continue
            o[STAIRS_KEY] = True
            done.append("%s: %d steps, %.0f cm high, %.0f cm deep" % (o.name, info["risers"], info["rise"] * 100,
                                                                    info["going"] * 100))
        if done:
            self.report({'INFO'}, "; ".join(done) + ". Rebuild the paths that cross them.")
        return {'FINISHED'}


classes = (PEOPLE_OT_mark_stairs,)


def register():
    for c in classes:
        bpy.utils.register_class(c)


def unregister():
    for c in reversed(classes):
        bpy.utils.unregister_class(c)
