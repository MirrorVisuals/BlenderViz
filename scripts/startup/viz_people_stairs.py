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
from mathutils import Matrix, Quaternion, Vector

STAIRS_KEY = "people_stairs"
STANCE = 0.58          # share of a step cycle a foot stays on its tread
MARGIN = 3.5           # metres before and after a flight where people already adapt their steps
BIN = 0.01             # metres: position table resolution for the steps onto and off a flight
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
    from viz_people_paths import curve_mesh_owner, curve_matrix
    ev = curve_mesh_owner(curve)
    me = ev.to_mesh()
    mw = curve_matrix(curve)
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
        lo, hi = -MARGIN, info["top"] + MARGIN       # room for the steps onto and off the flight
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


def _ease(x):
    x = min(1.0, max(0.0, x))
    return x * x * (3 - 2 * x)


def _hips_up(x):
    """Going up: the body rises early in the step, a little past its new height, then settles."""
    return 1.1 * _ease(x / 0.45) if x < 0.45 else 1.1 - 0.1 * _ease((x - 0.45) / 0.55)


def _hips_down(x):
    """Going down: the body stays up, then lowers while the moving foot reaches down."""
    return _ease((x - 0.3) / 0.7)


def _leg_up(x):
    """Going up: the moving foot rises quickly, a little above the step, then settles on it."""
    return 1 - (1 - x) ** 3 + 0.12 * math.sin(math.pi * x)


def plan_flight(up, rise, going, risers, ws, back, heel, ankle_h, Tw):
    """The footfalls of a person walking onto, along and off a flight of stairs.

    Positions are in the flight's own frame: y the way of walking, from the first riser (going
    up) or from the edge of the landing (going down); z up. Footfall j = 1 .. risers - 1 is on
    tread j, j = 0 and j <= 0 before the flight, j >= risers after it. Two steps on each side
    blend between the walk (step ws, the person's own) and one tread per step; weight w says how
    far the stair walk has taken over (0: the plain walk). Returns lists of y, z, w, step times."""
    sg = 1.0 if up else -1.0
    N = risers
    js = list(range(-2, N + 3))
    y, z, w = {}, {}, {}
    for j in range(0, N + 1):
        y[j] = (j - 1) * going + back
    y[-1] = y[0] - (ws + going) / 2
    y[-2] = y[-1] - ws
    y[N + 1] = y[N] + (ws + going) / 2
    y[N + 2] = y[N + 1] + ws
    for j in js:
        z[j] = sg * min(max(j, 0), N) * rise
        w[j] = 1.0 if 0 <= j <= N else (0.5 if j in (-1, N + 1) else 0.0)
    slow = 1.15 if up else 1.1
    T = {j: Tw * (1 + (slow - 1) * (w[j] + w[j + 1]) / 2) for j in js[:-1]}
    tau, t = {}, 0.0
    for j in js:
        tau[j] = t
        if j in T:
            t += T[j]
    return js, y, z, w, T, tau


def bake_stair_cycle(context, walker, rise, going, up, risers=8):
    """The stair walk of a walker (person + walk) for one flight: rise, going, number of risers,
    up or down. Made once and kept with the walkers. Returns the frames collection.

    It starts and ends as the person's plain walk (at the same moment of the stride), so a
    walker on a path changes to it and back without a jump."""
    import viz_people
    import viz_people_paths as PP
    import viz_people_retarget as RT
    key = "%s|stairs3|%s|%d|%d|%d" % (walker["people_walker"], "up" if up else "down",
                                      round(rise * 1000), round(going * 1000), risers)
    root = PP.walkers_root()
    for c in root.children:
        if c.get("people_stair_key") == key:
            return c
    cached = PP.cache_load(key, "people_stair_key")
    if cached is not None:
        return cached
    with PP.bake_scene(context) as ctx:
        return _bake_stair(ctx, walker, rise, going, up, risers, key, root)


def _bake_stair(context, walker, rise, going, up, risers, key, root):
    import viz_people
    import viz_people_paths as PP
    import viz_people_retarget as RT
    try:
        entry = json.loads(walker["people_entry"])
        motion = json.loads(walker["people_motion_def"])
    except Exception:
        raise ValueError("%s was made before stairs; make it again" % walker.name)
    sc = context.scene
    fps = sc.render.fps / sc.render.fps_base
    vl = context.view_layer
    keep_frame = sc.frame_current
    prog_ob = PP.progress_of(walker)
    wprog = [v.co.x for v in prog_ob.data.vertices]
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
        stepR = R.to_3x3() @ step

        def place(offset):
            top.matrix_world = Matrix.Translation(offset) @ R @ base
            vl.update()
        place(Vector())
        arm_w0 = arm.matrix_world.copy()
        mw = lambda: arm.matrix_world
        dg = context.evaluated_depsgraph_get()
        # the walk: where hips and ankles are, when each foot lands
        hp, ank = [], {"L": [], "R": []}
        for f in range(s, s + n + 1):
            sc.frame_set(f)
            hp.append(arm_w0 @ hips.head)
            for side in ("L", "R"):
                ank[side].append(arm_w0 @ legs[side][2].head)
        rel = {side: [(ank[side][i + 1].y - ank[side][i].y) - (hp[i + 1].y - hp[i].y) for i in range(n)]
               for side in ("L", "R")}
        stL, stR = _heel_strikes(rel["L"]), _heel_strikes(rel["R"])
        if len(stL) >= 2 and stL[1] - stL[0] > 8:
            i0, Lf = stL[0], stL[1] - stL[0]
        else:
            i0, Lf = 0, n
        f0 = s + i0
        iR = min(stR, key=lambda i: abs(i - (i0 + Lf / 2))) if stR else int(i0 + Lf / 2)
        sc.frame_set(f0)
        tmp, p0 = viz_people._world_points(body, dg)
        bpy.data.meshes.remove(tmp)
        floor0 = float(p0[:, 2].min())

        def local(v, frame):
            """A point of the walk in the walker's own frame (as a walker on a path has it)."""
            return Vector((v.x - hp[0].x, v.y - stepR.y * (frame - s) - hp[0].y, v.z - floor0))
        ankle_h = min(ank["L"][i].z for i in range(i0, min(n, i0 + Lf))) - floor0
        lat = {side: float(np.mean([ank[side][i].x - hp[i].x for i in range(i0, min(n, i0 + Lf))])) for side in ("L", "R")}
        A = {"L": local(ank["L"][i0], s + i0).y, "R": local(ank["R"][iR], s + iR).y}
        ws = (wprog[min(n, i0 + Lf)] - wprog[i0]) / 2 if i0 + Lf <= n else speed * Lf / fps / 2
        foot_rot = {}
        for side, at_ in (("L", 0.3), ("R", 0.8)):
            sc.frame_set(f0 + int(at_ * Lf))
            foot_rot[side] = (arm_w0 @ legs[side][2].matrix).to_3x3().normalized()
        sc.frame_set(f0 + int(0.3 * Lf))
        tmp, pm = viz_people._world_points(body, dg)
        bpy.data.meshes.remove(tmp)
        a_ = arm_w0 @ legs["L"][2].head
        near = pm[(pm[:, 2] < floor0 + 0.06) & (np.abs(pm[:, 0] - a_.x) < 0.12) & (np.abs(pm[:, 1] - a_.y) < 0.35)]
        toe = float(near[:, 1].max() - a_.y) if len(near) else 0.18
        heel = float(a_.y - near[:, 1].min()) if len(near) else 0.06
        back = max(0.02, going - toe - 0.015) if up else min(going - 0.02, heel + 0.35 * ankle_h + 0.02)
        sg = 1.0 if up else -1.0
        slope = rise / going
        N = risers
        js, Y, Z, W, T, tau = plan_flight(up, rise, going, N, ws, back, heel, ankle_h, Lf / 2)
        foot = {j: ("L" if (j + 2) % 2 == 0 else "R") for j in js + [-3]}
        Y[-3], Z[-3], W[-3] = Y[-2] - ws, 0.0, 0.0
        P = {j: Y[j] - A[foot[j]] for j in js}          # where the walker's origin is at each footfall
        if DEBUG is not None:
            DEBUG.append({"f0": f0, "Lf": Lf, "n": n, "ws": ws, "back": back, "ankle_h": ankle_h, "lat": lat,
                          "toe": toe, "heel": heel, "A": A})

        def state(t):
            """(step j, fraction x) at time t."""
            for j in js[:-1]:
                if t < tau[j + 1] - 1e-9:
                    return j, (t - tau[j]) / T[j]
            return js[-2], 1.0

        def swing_path(j, x, side):
            """The plan for the foot that lands at footfall j + 1, during step j."""
            x0 = 0.12
            ya, za = Y[j - 1], Z[j - 1]
            yb, zb = Y[j + 1], Z[j + 1]
            if x < x0:
                return Vector((lat[side], ya, za + ankle_h)), 0.0, None
            sw = (x - x0) / (1 - x0)
            if abs(zb - za) < 1e-4:
                return Vector((lat[side], ya + (yb - ya) * _ease(sw), za + ankle_h + 0.05 * math.sin(math.pi * sw))), 0.0, None
            if up:
                yy = ya + (yb - ya) * _ease((sw - 0.15) / 0.85)
                zz = za + (zb - za) * _leg_up(sw) + 0.03 * math.sin(math.pi * sw)
                return Vector((lat[side], yy, zz + ankle_h)), 0.0, None
            # down: forward, low, to just past the edge of the step the other foot stands on,
            # then reach down with the toes pointing down
            ey, ez = j * going + heel + 0.35 * ankle_h + 0.01, Z[j] + ankle_h + 0.01
            if sw < 0.5:
                ys = [(0.0, ya), (0.2, (j - 1) * going + heel + 0.01), (0.5, ey)]
                zs = [(0.0, za + ankle_h), (0.2, za + ankle_h + 0.03), (0.5, ez)]
                return Vector((lat[side], _hermite(ys, sw), _hermite(zs, sw))), 0.0, None
            r_ = (sw - 0.5) / 0.5
            return Vector((lat[side], ey + (yb - ey) * r_, ez)), 18.0 * math.sin(math.pi * r_), zb + ankle_h

        def segment_times(j_from, j_to, include_end):
            t0, t1 = tau[j_from], tau[j_to]
            k = max(1, int(round(t1 - t0)))
            out = [t0 + (t1 - t0) * i / k for i in range(k)]
            if include_end:
                out.append(t1)
            return out
        # which steps are baked: all of them for a short flight; for a longer one the steps
        # onto the flight, one repeating stride (two treads) and the steps off it
        jb = 2 + 2 * ((N - 1 - 2) // 2)
        periodic = N >= 6 and jb >= 4
        segs = [("in", -2, 2, False), ("per", 2, 4, False), ("out", jb, N + 2, True)] if periodic else \
               [("in", -2, N + 2, True)]
        name = "%s %s stairs %s %d" % (entry["key"][:20], motion["name"][:12], "up" if up else "down", N)
        col = bpy.data.collections.new(name)
        root.children.link(col)
        pts, meshes, Ps, seg_ranges = [], [], [], {}
        q_up = Quaternion((1, 0, 0, 0))
        # the bones as the walk leaves them: channels the walk does not key keep these, so
        # what is turned on one frame must not carry over into the next
        sc.frame_set(f0)
        rest = [(pb, pb.location.copy(), pb.rotation_quaternion.copy(), pb.rotation_euler.copy(),
                 pb.rotation_axis_angle[:], pb.scale.copy()) for pb in arm.pose.bones]

        def reset_pose():
            for pb, lo, rq, re_, ra, scl in rest:
                pb.location, pb.rotation_quaternion, pb.rotation_euler = lo, rq, re_
                pb.rotation_axis_angle, pb.scale = ra, scl
        for seg, ja, jb_, inc in segs:
            first = len(meshes)
            for t in segment_times(ja, jb_, inc):
                j, x = state(t)
                ww = W[j] + (W[j + 1] - W[j]) * _ease(x)
                pnow = P[j] + (P[j + 1] - P[j]) * x
                phase = f0 + (j + 2 + x) * Lf / 2
                fr = s + ((phase - s) % n)
                reset_pose()
                sc.frame_set(int(fr), subframe=fr - int(fr))
                h = arm_w0 @ hips.head
                hl = local(h, fr)
                if up:
                    support = Z[j - 1] + (Z[j] - Z[j - 1]) * _hips_up(x)
                else:
                    support = Z[j] + (Z[j + 1] - Z[j]) * _hips_down(x)
                want = Vector((hl.x, pnow + hl.y, hl.z + support - (0.03 if up else 0.02) * ww))
                place(Vector((want.x - h.x, want.y - h.y, want.z + floor0 - h.z)))
                # posture: a little forward going up; upright, head down a little, going down
                if spine and head_b is not None and ww > 0:
                    base_w = mw() @ spine[0].head
                    v = mw() @ head_b.head - base_w
                    if up:
                        lean = math.radians(6) * ww
                        want_v = Matrix.Rotation(-lean, 3, 'X') @ v
                    else:
                        want_v = v.copy()
                        straight = Vector((v.x, -0.03 * v.length, 0.0))
                        straight.z = math.sqrt(max(1e-6, v.length ** 2 - straight.x ** 2 - straight.y ** 2))
                        want_v = v.lerp(straight, ww)
                    if v.angle(want_v, 0.0) < math.radians(25):          # a small correction, never a fall
                        _turn_bone(spine[0], arm, base_w, base_w + v, base_w + want_v)
                    vl.update()
                    if not up:
                        hb = mw() @ head_b.head
                        hv = mw() @ head_b.tail - hb
                        _turn_bone(head_b, arm, hb, hb + hv, hb + Matrix.Rotation(-math.radians(10) * ww, 3, 'X') @ hv)
                        vl.update()
                for side in ("L", "R"):
                    th, sh, ft = legs[side]
                    fk_pos = mw() @ ft.head
                    fk_rot = (mw() @ ft.matrix).to_3x3().normalized()
                    if foot[j] == side:
                        plan, pitch, land = Vector((lat[side], Y[j], Z[j] + ankle_h)), 0.0, None
                    else:
                        plan, pitch, land = swing_path(j, x, side)
                    if land is not None:
                        H = mw() @ th.head
                        leg = (mw() @ sh.head - H).length + (mw() @ ft.head - mw() @ sh.head).length
                        horiz = math.hypot(plan.x - H.x, plan.y - H.y)
                        zext = H.z - math.sqrt(max(0.0, (0.97 * leg) ** 2 - horiz ** 2))
                        plan = Vector((plan.x, plan.y, max(land + toe * math.sin(math.radians(pitch)), min(plan.z, zext))))
                    # the plan, in the stair frame (z from the flight's foot or landing)
                    plan_w = Vector((plan.x, plan.y, plan.z + floor0))
                    tgt = fk_pos.lerp(plan_w, ww)
                    rot_plan = Matrix.Rotation(-math.radians(pitch), 3, 'X') @ foot_rot[side] if pitch else foot_rot[side]
                    rot = fk_rot.to_quaternion().slerp(rot_plan.to_quaternion(), ww).to_matrix()
                    _solve_leg(arm, th, sh, ft, tgt, Vector((0.0, 1.0, 0.25)), rot)
                vl.update()
                me, p = viz_people._world_points(body, dg)
                shift = np.array([0.0, pnow, floor0 + sg * slope * pnow], np.float32)
                p = p - shift
                me.vertices.foreach_set("co", p.ravel())
                me.update()
                me.name = "%s_%03d" % (name, len(meshes))
                pts.append(p); meshes.append(me); Ps.append(pnow)
            seg_ranges[seg] = (first, len(meshes))
        # a person that came out bent or tipped over is better left off the stairs than shown falling
        tall = float(p0[:, 2].max() - p0[:, 2].min())
        low = min(float(q[:, 2].max() - q[:, 2].min()) for q in pts) if pts else tall
        if low < 0.85 * tall:
            for me in meshes:
                bpy.data.meshes.remove(me)
            bpy.data.collections.remove(col)
            top.matrix_world = base
            sc.frame_set(keep_frame)
            raise ValueError("%s: the stair walk comes out bent (%.2f of %.2f m tall)" % (entry["key"], low, tall))
        for i, me in enumerate(meshes):
            nxt = pts[min(i + 1, len(pts) - 1)]
            a = me.attributes.new("velocity", 'FLOAT_VECTOR', 'POINT'); a.data.foreach_set("vector", ((nxt - pts[i]) * fps).ravel())
            col.objects.link(bpy.data.objects.new(me.name, me))
        top.matrix_world = base
    sc.frame_set(keep_frame)
    # position tables for playback: bins (BIN metres) -> frame, and frame -> position
    bins = []

    def add_bins(lo_i, hi_i):
        c0, c1 = Ps[lo_i], Ps[hi_i - 1]
        nb = max(1, int(math.ceil((c1 - c0) / BIN)) + 1)
        start = len(bins)
        k = lo_i
        for b in range(nb):
            c = c0 + b * BIN
            while k + 1 < hi_i and Ps[k + 1] <= c + 1e-9:
                k += 1
            bins.append(k)
        return start, nb, c0
    in_s, in_n, in_c0 = add_bins(*seg_ranges["in"])
    col["people_bins_in"] = (in_s, in_n, in_c0)
    if "per" in seg_ranges:
        o_s, o_n, o_c0 = add_bins(*seg_ranges["out"])
        col["people_bins_out"] = (o_s, o_n, o_c0)
        pa, pb = seg_ranges["per"]
        col["people_periodic"] = (pa, pb - pa, Ps[pa], 2 * going)
    for nm, vals in (("table", bins), ("P", Ps)):
        tme = bpy.data.meshes.new(col.name + " " + nm)
        tme.vertices.add(len(vals))
        tme.vertices.foreach_set("co", [c for v in vals for c in (float(v), 0.0, 0.0)])
        tme.update()
        tob = bpy.data.objects.new(tme.name, tme)
        root.objects.link(tob)
        col["people_" + nm] = tob.name
    n_steps = len(js) - 1
    col["people_frames"] = seg_ranges["per"][1] - seg_ranges["per"][0] if "per" in seg_ranges else len(meshes)
    col["people_frames_all"] = len(meshes)
    col["people_range"] = (Ps[0], Ps[-1])                  # in the flight's own frame
    col["people_phase_in"] = float(i0)                     # walk frame (of the walker) at the start ...
    col["people_phase_out"] = float((i0 + n_steps * Lf / 2) % n)   # ... and at the end
    col["people_risers"] = risers
    col["people_stair_key"] = key
    col["people_up"] = up
    col["people_rise"] = rise
    col["people_going"] = going
    col["people_stride"] = 2 * going
    col["people_speed"] = (Ps[-1] - Ps[0]) * fps / max(1.0, tau[js[-1]])
    col["people_time"] = tau[js[-1]]
    col["people_person"] = walker.get("people_person", "")
    PP.cache_save(key, col)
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
