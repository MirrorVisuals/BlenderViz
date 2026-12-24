"""BlenderViz people: walkers on paths.

Draw a curve, press New People Path, and it fills with people walking both ways in lanes. Every
person in a lane walks at the lane's speed, with their step rate matched to it, so feet keep their
footing and nobody walks through the person ahead. People stay on a ground object (slopes, steps)
when one is set. Walkers are baked once (person + walking motion) and shared by all paths.
"""
import json
import os
import math
import random
from contextlib import contextmanager

import bpy
from bpy.props import (BoolProperty, CollectionProperty, EnumProperty, FloatProperty, IntProperty, PointerProperty,
                       StringProperty)
from mathutils import Matrix, Vector

WALKERS = "People Walkers"
FEMALE_NAMES = ("alison", "carla", "claudia", "emma", "fabienne", "helen", "jessica", "julia", "mei", "sophia",
                "kati", "petra", "melinda", "ashley", "grace", "belle", "carina", "celina", "myriam", "amaya",
                "diana", "esmee", "karen", "ina", "ramona", "valeska", "lilly", "francine", "yanelle", "bao")


def is_woman(key):
    k = key.lower()
    return any(w in k for w in ("wom", "girl", "female", "_w_")) or any(n in k for n in FEMALE_NAMES)


# ---------------------------------------------------------------- walkers (baked person + walk)

def walkers_root():
    col = bpy.data.collections.get(WALKERS)
    if col is None:
        col = bpy.data.collections.new(WALKERS)
    sc = bpy.context.scene
    if col.name not in sc.collection.children:
        sc.collection.children.link(col)
    lc = next((l for l in bpy.context.view_layer.layer_collection.children if l.collection == col), None)
    if lc:
        lc.exclude = True
    col.hide_render = True
    return col


def walker_types():
    root = bpy.data.collections.get(WALKERS)
    return [c for c in root.children if c.get("people_frames") and c.get("people_walker")] if root else []


BAKE_VERSION = 7
_CACHE_PROPS = ("people_progress", "people_table", "people_P")


def _cache_path(key):
    import hashlib
    import viz_people
    h = hashlib.md5(("%s|v%d" % (key, BAKE_VERSION)).encode("utf-8")).hexdigest()
    return os.path.join(viz_people._cache_dir("baked"), h + ".blend")


def cache_load(key, tag):
    """A baked walker, actor or stair walk made before (in any file), appended from the bake cache."""
    if key.startswith("own_"):       # a person in this file: may be changed here, and quick to bake
        return None
    path = _cache_path(key)
    if not os.path.exists(path):
        return None
    try:
        with bpy.data.libraries.load(path, link=False) as (src, dst):
            dst.collections = list(src.collections)
            dst.objects = list(src.objects)
    except Exception as e:
        print("people: bake cache:", e)
        return None
    col = next((c for c in dst.collections if c is not None and c.get(tag) == key), None)
    if col is None:
        return None
    root = walkers_root()
    root.children.link(col)
    own = set(col.all_objects)
    by_name = {}
    for o in dst.objects:
        if o is None or o in own:
            continue
        if not o.users_collection:
            root.objects.link(o)
        by_name[o.get("people_cache_name", o.name)] = o
    for prop in _CACHE_PROPS:
        if prop in col and col[prop] in by_name:
            col[prop] = by_name[col[prop]].name
    return col


def cache_save(key, col):
    """Keep a baked walker, actor or stair walk for every later file."""
    if key.startswith("own_"):
        return
    extras = []
    for prop in _CACHE_PROPS:
        o = bpy.data.objects.get(col.get(prop, ""))
        if o is not None:
            o["people_cache_name"] = o.name
            extras.append(o)
    try:
        bpy.data.libraries.write(_cache_path(key), {col, *extras}, path_remap='ABSOLUTE', compress=True)
    except Exception as e:
        print("people: bake cache:", e)


def progress_of(col):
    """The walker's progress table object; walkers baked before foot locking get an even one."""
    ob = bpy.data.objects.get(col.get("people_progress", ""))
    if ob is not None:
        return ob
    import viz_people
    sc = bpy.context.scene
    n = int(col["people_frames"])
    stride = col["people_speed"] * n / (sc.render.fps / sc.render.fps_base)
    return viz_people.progress_object(col, [stride * i / n for i in range(n + 1)], walkers_root())


@contextmanager
def bake_scene(context):
    """Bake in an empty scene of its own: each frame change then evaluates only the person being
    baked, not everything else in the file (traffic, crowds), which made baking very slow. Needs a
    window to show that scene in; without one (background) it bakes where it is."""
    win = getattr(context, "window", None)
    if win is None:
        yield context
        return
    sc = context.scene
    walkers_root()
    tmp = bpy.data.scenes.new("_people_bake")
    tmp.render.fps, tmp.render.fps_base = sc.render.fps, sc.render.fps_base
    motions = bpy.data.collections.get("People Motions")
    if motions is not None:                              # the motion rigs the people copy must be there too
        tmp.collection.children.link(motions)
    keep = win.scene
    win.scene = tmp
    try:
        if motions is not None:
            for lc in bpy.context.view_layer.layer_collection.children:
                if lc.collection == motions:
                    lc.exclude = False
                    lc.hide_viewport = True
        yield bpy.context
    finally:
        win.scene = keep
        bpy.data.scenes.remove(tmp)
        walkers_root()


def body_of(entry, skinned):
    """What to bake of a person: all parts of the ones that bring their own motions (their clothes
    and hair are separate meshes), else the largest mesh."""
    import viz_people
    if entry["format"] == "own" and len(skinned) > 1:
        return viz_people.Body(skinned)
    return max(skinned, key=lambda o: len(o.data.vertices))


@contextmanager
def posed_person(context, entry, motion):
    """The person made real in the scene with the motion on its rig: (objects, armature, action,
    body mesh). Everything is removed again afterwards."""
    import viz_people_browser as B
    import viz_people_retarget as RT
    person = B.get_person(context, entry)
    sc = context.scene
    keep_frame = sc.frame_current
    inst = bpy.data.objects.new("_walker_tmp", None)
    inst.instance_type = 'COLLECTION'; inst.instance_collection = person
    sc.collection.objects.link(inst)
    objs, arm = RT.make_person_real(context, inst)
    body = None
    try:
        if arm is None:
            raise ValueError("%s has no rig" % entry["key"])
        act = RT.apply_motion(context, arm, motion, loop=False)
        skinned = [o for o in objs if o.type == 'MESH' and any(m.type == 'ARMATURE' for m in o.modifiers)]
        if not skinned:
            raise ValueError("%s has no skinned body" % entry["key"])
        body = body_of(entry, skinned)
        yield objs, arm, act, body
    finally:
        if hasattr(body, "free"):
            body.free()
        RT.remove_person(objs)
        sc.frame_set(keep_frame)


def make_walker(context, entry, motion):
    """Bake a person walking with a motion; reused when it exists. Returns the frames collection."""
    import viz_people
    key = "%s|%s" % (entry["id"], motion["id"])
    for c in walker_types():
        if c.get("people_walker") == key:
            return c
    col = cache_load(key, "people_walker")
    if col is not None:
        return col
    with bake_scene(context) as ctx:
        return _bake_walker(ctx, entry, motion, key)


def _bake_walker(context, entry, motion, key):
    import viz_people
    with posed_person(context, entry, motion) as (objs, arm, act, body):
        col, n, speed = viz_people.bake_cycle(body, arm, act, "%s %s" % (entry["key"][:24], motion["name"][:16]),
                                              frames_parent=walkers_root())
        if speed < 0.2:
            raise ValueError("%s does not walk (%.2f m/s)" % (motion["name"], speed))
        col["people_walker"] = key
        col["people_person"] = entry["key"]
        col["people_motion"] = motion["name"]
        col["people_entry"] = json.dumps(entry)          # kept so stairs walks can be made later
        col["people_motion_def"] = json.dumps(motion)
        progress_of(col)
        cache_save(key, col)
        return col


def default_walk(entry, motions):
    """A walking motion for the person: its own when it is a walking person, else a walk suited
    to a woman or a man from the motions found."""
    if entry["format"] == "own":
        import viz_people_retarget as RT
        return RT.own_motion("Walk")
    by_name = {m["name"].lower(): m for m in motions}
    if entry["kind"] == "animated" and "walk" in entry["key"].lower():
        own = next((m for m in motions if m["id"] == "person:" + entry["id"]), None)
        if own:
            return own
    order = ("woman_walk_cycles", "walk_default") if is_woman(entry["key"]) else ("walk_default", "man_walk_cycles")
    for n in order:
        if n in by_name:
            return by_name[n]
    return next((m for m in motions if "walk" in m["name"].lower() and "cross" not in m["name"].lower()), None)


# ---------------------------------------------------------------- settings

class PeopleWalkerRef(bpy.types.PropertyGroup):
    collection: PointerProperty(type=bpy.types.Collection)
    weight: FloatProperty(name="Share", default=1.0, min=0.0, soft_max=5.0, update=lambda s, c: _rebuild_owner(s))


def _rebuild_owner(item):
    ob = item.id_data
    if isinstance(ob, bpy.types.Object) and ob.people_path.curve:
        rebuild(ob)


def _upd(self, context):
    rebuild(self.id_data)


def _curve_poll(self, ob):
    return ob.type == 'CURVE'


def _mesh_poll(self, ob):
    return ob.type == 'MESH' and not ob.people_path.curve


class PeoplePath(bpy.types.PropertyGroup):
    curve: PointerProperty(name="Path", type=bpy.types.Object, poll=_curve_poll, update=_upd,
                           description="The curve the people walk along")
    ground: PointerProperty(name="Ground", type=bpy.types.Object, poll=_mesh_poll, update=_upd,
                            description="People keep their feet on this object (slopes, steps); none keeps them on the path")
    spacing: FloatProperty(name="Spacing", default=3.0, min=0.6, soft_max=20.0, unit='LENGTH', update=_upd,
                           description="Distance between people walking in the same lane")
    lanes: IntProperty(name="Lanes", default=2, min=1, max=8, update=_upd, description="Lanes in each direction")
    lane_width: FloatProperty(name="Lane Width", default=0.75, min=0.3, soft_max=2.0, unit='LENGTH', update=_upd)
    direction: EnumProperty(name="Direction", update=_upd, default='BOTH',
                            items=(('BOTH', "Both Ways", "People walk in both directions, each on their own side"),
                                   ('ALONG', "Along", "Everybody walks the way the curve goes"),
                                   ('AGAINST', "Against", "Everybody walks against the way the curve goes")))
    share_along: FloatProperty(name="Share Along", default=0.5, min=0.0, max=1.0, subtype='FACTOR', update=_upd,
                               description="With both ways: how many of the people walk the way the curve goes")
    speed: FloatProperty(name="Speed", default=1.25, min=0.3, soft_max=2.5, unit='VELOCITY', update=_upd,
                         description="Walking speed (metres per second)")
    speed_var: FloatProperty(name="Speed Variation", default=0.12, min=0.0, max=0.5, subtype='FACTOR', update=_upd,
                             description="How much the speed differs between lanes")
    jitter: FloatProperty(name="Gaps", default=0.6, min=0.0, max=1.0, subtype='FACTOR', update=_upd,
                          description="How uneven the gaps between people are")
    side_jitter: FloatProperty(name="Sideways", default=0.12, min=0.0, soft_max=0.5, unit='LENGTH', update=_upd,
                               description="How far people wander from the middle of their lane")
    seed: IntProperty(name="Seed", default=1, update=_upd)
    avoid_people: BoolProperty(name="Avoid People in Areas", default=True, update=_upd,
                               description="Walkers step aside around people standing and sitting in areas")
    obstacles: PointerProperty(name="Obstacles", type=bpy.types.Collection, update=_upd,
                               description="Walkers step aside around these objects (walls, furniture, planters)")
    avoid_distance: FloatProperty(name="Keep Away", default=0.8, min=0.2, soft_max=3.0, unit='LENGTH', update=_upd,
                                  description="How far walkers keep from people and obstacles")
    avoid_walkers: BoolProperty(name="Make Room for Oncoming", default=True, update=_upd,
                                description="People walking towards each other see each other coming and both "
                                            "move a little to their own side")
    look_ahead: FloatProperty(name="Look Ahead", default=3.0, min=0.0, soft_max=10.0, unit='LENGTH', update=_upd,
                              description="How far ahead walkers see others and obstacles: the further, the earlier "
                                          "and gentler they step aside")
    personal_space: FloatProperty(name="Passing Gap", default=0.9, min=0.3, soft_max=2.0, unit='LENGTH', update=_upd,
                                  description="Distance two people keep between them when they pass each other")
    past_ends: FloatProperty(name="Walk Past Ends", default=0.0, min=0.0, soft_max=10.0, unit='LENGTH', update=_upd,
                             description="Open paths: people come in at one end and leave at the other, walking this "
                                         "far past the end first (put the ends behind a door or out of view). "
                                         "Closed curves loop")
    use_stairs: BoolProperty(name="Climb Stairs", default=True, update=_upd,
                             description="People walk up and down objects marked as stairs, one tread per step")
    walkers: CollectionProperty(type=PeopleWalkerRef)
    walker_index: IntProperty()


# ---------------------------------------------------------------- building

OBSTACLES = "People Obstacle Points"


def refresh_obstacles():
    """One flat point cloud of everyone standing or sitting in areas, for walkers to avoid."""
    pts = []
    for o in bpy.data.objects:
        if o.type == 'MESH' and getattr(o, "people_area", None) is not None and o.people_area.area:
            mw = o.matrix_world
            pts += [(mw @ v.co) for v in o.data.vertices]
    ob = bpy.data.objects.get(OBSTACLES)
    if ob is None:
        ob = bpy.data.objects.new(OBSTACLES, bpy.data.meshes.new(OBSTACLES))
        walkers_root().objects.link(ob)
    me = ob.data
    me.clear_geometry()
    me.vertices.add(len(pts))
    if pts:
        me.vertices.foreach_set("co", [c for p in pts for c in (p.x, p.y, 0.0)])
    me.update()
    return ob


def is_closed(curve):
    sp = curve.data.splines if curve.type == 'CURVE' else ()
    return bool(sp) and all(s.use_cyclic_u for s in sp)


def path_line(ob):
    """The curve people walk along. One with a thickness is a surface to the nodes, and of one with
    several lines they would only walk the first but be counted for all: those get a hidden copy,
    the first line without the thickness (made again by every update)."""
    curve = ob.people_path.curve
    cd = curve.data
    line = ob.get("people_line")
    if not (cd.bevel_depth or cd.extrude or cd.bevel_object or len(cd.splines) > 1):
        if isinstance(line, bpy.types.Object):
            old = line.data
            bpy.data.objects.remove(line)
            if old.users == 0:
                bpy.data.curves.remove(old)
            del ob["people_line"]
        return curve
    cd = cd.copy()
    cd.bevel_depth = cd.extrude = 0.0
    cd.bevel_object = None
    for sp in list(cd.splines)[:0:-1]:
        cd.splines.remove(sp)
    if not isinstance(line, bpy.types.Object):
        line = bpy.data.objects.new(ob.name + " Line", cd)
        walkers_root().objects.link(line)
        ob["people_line"] = line
    else:
        old, line.data = line.data, cd
        if old.users == 0:
            bpy.data.curves.remove(old)
    line.parent = curve      # it goes where the curve goes
    line.matrix_parent_inverse.identity()
    line.matrix_basis.identity()
    bpy.context.view_layer.update()
    return line


def curve_matrix(curve):
    """Where the curve is; the hidden copy's own matrix is not kept up to date."""
    if curve.parent and curve.name not in bpy.context.view_layer.objects:
        return curve.parent.matrix_world @ curve.matrix_parent_inverse @ curve.matrix_basis
    return curve.matrix_world


def curve_mesh_owner(curve):
    """The object to take the curve's mesh from: one in a switched off collection is not evaluated."""
    if curve.name in bpy.context.view_layer.objects:
        return curve.evaluated_get(bpy.context.evaluated_depsgraph_get())
    return curve


def curve_length(curve):
    ev = curve_mesh_owner(curve)
    me = ev.to_mesh()
    mw = curve_matrix(curve)
    L = sum(((mw @ me.vertices[e.vertices[1]].co) - (mw @ me.vertices[e.vertices[0]].co)).length for e in me.edges)
    ev.to_mesh_clear()
    return L


def _prog_at(wp, phase):
    n = len(wp) - 1
    phase %= n
    i = int(phase)
    return wp[i] + (wp[min(i + 1, n)] - wp[i]) * (phase - i)


def _stair_timing(at, stairs, cycles, t, d, L, ext, cyclic):
    """For one walker: where on the path it shows a stair walk (one region per flight it can
    climb), and how far its walk carries it there. Each region's length in "effort" (walked
    distance) is chosen so that the walk is at the stride moment the stair walk starts with when
    the walker reaches it, and at the one it ends with when it leaves; the flat stretches between
    regions are stretched or shrunk a little for the same reason, and the start position is
    snapped, so walkers change between their walk and the stair walk without a jump."""
    S = float(t.get("people_stride") or 1.0)
    wp = [v.co.x for v in progress_of(t).data.vertices]
    regs = []
    for i, iv in enumerate(stairs):
        span = max(iv["b"] - iv["a"], 1e-3)
        dcds = (iv["cb"] - iv["ca"]) / span
        at.setdefault("ra%d" % i, []).append(0.0)
        at.setdefault("rl%d" % i, []).append(0.0)
        at.setdefault("rok%d" % i, []).append(0.0)
        if abs(dcds) < 0.2:
            continue
        up = d * dcds > 0
        cyc = cycles[i].get((t.name, up))
        if cyc is None:
            continue
        p0, p1 = cyc["people_range"]
        top = iv["info"]["top"]
        c_lo, c_hi = (p0, p1) if up else (top - p1, top - p0)
        sa, sb = sorted((iv["a"] + (c_lo - iv["ca"]) / dcds, iv["a"] + (c_hi - iv["ca"]) / dcds))
        sa, sb = max(sa, iv["a"]), min(sb, iv["b"])
        if sb - sa < 0.3:
            continue
        pin, pout = _prog_at(wp, cyc["people_phase_in"]), _prog_at(wp, cyc["people_phase_out"])
        base = (pout - pin) % S
        nat = cyc["people_time"] * S / (len(wp) - 1)
        E = base + S * max(0, round((nat - base) / S))
        if E < 0.3:
            E += S
        regs.append({"i": i, "sa": sa, "sb": sb, "E": E, "pin": pin, "pout": pout})
        at["ra%d" % i][-1] = sa
        at["rl%d" % i][-1] = sb - sa
        at["rok%d" % i][-1] = 1.0
    segs = []                     # (start, real length, effort length), in path order
    for r in regs:
        segs.append([r["sa"], r["sb"] - r["sa"], r["E"]])
    if regs:
        order = sorted(regs, key=lambda r: r["sa"], reverse=(d < 0))
        entry = lambda r: r["sa"] if d > 0 else r["sb"]
        leave = lambda r: r["sb"] if d > 0 else r["sa"]

        def gap(r0, r1, pieces):
            """Stretch the flat path from leaving r0 to reaching r1 (given as path pieces)."""
            real = sum(l for _, l in pieces)
            if real < 0.3:
                return
            dlt = ((r1["pin"] - r0["pout"] - real) % S)
            if dlt > S / 2:
                dlt -= S
            want = real + dlt
            if want < 0.3:
                want += S
            st, ln = max(pieces, key=lambda pc: pc[1])
            segs.append([st, ln, ln + (want - real)])
        for r0, r1 in zip(order, order[1:]):
            a_, b_ = sorted((leave(r0), entry(r1)))
            gap(r0, r1, [(a_, b_ - a_)])
        # back round to the first flight: over the path's end (and the walk past the ends)
        last, first = order[-1], order[0]
        if d > 0:
            pieces = [(leave(last), L - leave(last)), (0.0, entry(first))]
        else:
            pieces = [(0.0, leave(last)), (entry(first), L - entry(first))]
        if not cyclic:
            pieces = [(st, ln) for st, ln in pieces]
            # the walk past both ends counts as path too (not stretched)
            gap_real_extra = 2 * ext
            pc = max(pieces, key=lambda pc: pc[1])
            real = sum(l for _, l in pieces) + gap_real_extra
            dlt = ((first["pin"] - last["pout"] - real) % S)
            if dlt > S / 2:
                dlt -= S
            if pc[1] > 0.3 and pc[1] + dlt > 0.1:
                segs.append([pc[0], pc[1], pc[1] + dlt])
        else:
            gap(last, first, pieces)
    segs.sort(key=lambda sg: sg[0])
    extra = 0.0
    nseg = 2 * len(stairs) + 2
    for k in range(nseg):
        if k < len(segs):
            st, ln, eff = segs[k]
            f = ln / eff if eff > 1e-6 else 1.0
        else:
            st, ln, eff, f = 0.0, 0.0, 0.0, 1.0
        at.setdefault("sa%d" % k, []).append(st)
        at.setdefault("sl%d" % k, []).append(ln)
        at.setdefault("sf%d" % k, []).append(f)
        at.setdefault("ea%d" % k, []).append(st + extra)
        extra += eff - ln
    elen = L + extra
    at.setdefault("elen", []).append(elen)
    # spread the start over the longer walk, then snap it to the stride moment for the first flight
    s0 = at["s0"][-1] * (elen + 2 * ext) / (L + 2 * ext)
    if regs:
        first = sorted(regs, key=lambda r: r["sa"], reverse=(d < 0))[0]
        s_in = first["sa"] if d > 0 else first["sb"]
        e_in = s_in + sum((eff - ln) for st, ln, eff in segs if st + ln <= s_in + 1e-9)
        target = e_in - d * first["pin"]
        s0 = target + S * round((s0 - target) / S)
    at["s0"][-1] = s0


def rebuild(ob):
    """Make the walker points (and the node setup) for a path object from its settings."""
    p = ob.people_path
    if p.curve is None:
        return
    sc = bpy.context.scene
    fps = sc.render.fps / sc.render.fps_base
    types, seen = [], set()
    for w in p.walkers:       # each walker once, even when added twice
        c = w.collection
        if c and w.weight > 0 and c.get("people_frames") and c.name not in seen:
            seen.add(c.name); types.append((c, w.weight))
    line = path_line(ob)
    L = curve_length(line)
    cyclic = is_closed(p.curve)
    ext = 0.0 if cyclic else p.past_ends
    Lt = L + 2 * ext          # length a walker covers before coming back in
    stairs, cycles = [], {}
    if p.use_stairs and types:
        import viz_people_stairs as ST
        stairs = ST.path_intervals(line)[:4]
        for i, iv in enumerate(stairs):
            cycles[i] = ST.stair_cycles(bpy.context, [t for t, _ in types], iv["info"]["rise"], iv["info"]["going"],
                                        iv["info"]["risers"])
        # people who cannot climb these stairs stay off this path (they would float over the steps)
        able = [(t, w) for t, w in types if all((t.name, True) in c and (t.name, False) in c for c in cycles.values())]
        if able:
            types = able
    rnd = random.Random(p.seed)
    co, at = [], {k: [] for k in ("s0", "lat", "dir", "vel", "frames", "kind", "rate", "offset", "stride")}
    if types and L > 0.1:
        total_w = sum(w for _, w in types)
        full = max(1, int(Lt / p.spacing))
        if p.direction == 'BOTH':
            plan = [(1, min(1.0, 2 * p.share_along)), (-1, min(1.0, 2 * (1 - p.share_along)))]
        else:
            plan = [(1 if p.direction == 'ALONG' else -1, 1.0)]
        for d, fill in plan:
            per_lane = int(round(full * fill))
            for j in range(p.lanes):
                v = p.speed * (1.0 + rnd.uniform(-p.speed_var, p.speed_var))
                if p.direction == 'BOTH':
                    lat = d * p.lane_width * (j + 0.5)          # keep to the right
                else:
                    lat = p.lane_width * (j - (p.lanes - 1) / 2.0)   # one way: lanes centred on the curve
                for k in range(per_lane):
                    r = rnd.uniform(0, total_w)
                    ti = 0
                    while ti < len(types) - 1 and r > types[ti][1]:
                        r -= types[ti][1]; ti += 1
                    t = types[ti][0]
                    nat = t["people_speed"]
                    s0 = (k + 0.5 + rnd.uniform(-0.5, 0.5) * p.jitter) * Lt / max(per_lane, 1)
                    co.append((0, 0, 0))
                    at["s0"].append(s0)
                    at["lat"].append(lat + rnd.uniform(-p.side_jitter, p.side_jitter))
                    at["dir"].append(float(d))
                    at["vel"].append(v / fps)
                    at["frames"].append(float(t["people_frames"]))
                    at["kind"].append(float(ti))
                    at["rate"].append(max(0.5, min(2.0, v / max(nat, 0.1))))
                    progress_of(t)
                    at["stride"].append(float(t.get("people_stride") or nat * t["people_frames"] / fps))
                    at["offset"].append(rnd.uniform(0, t["people_frames"]))
                    # stairs: slower along them (an "effort" distance longer than the real one),
                    # and which stair walk this person uses on each flight
                    if stairs:
                        _stair_timing(at, stairs, cycles, t, d, L, ext, cyclic)
    old = bpy.data.collections.get(ob.name + " Frames")   # left by earlier versions
    if old is not None:
        bpy.data.collections.remove(old)
    me = ob.data
    me.clear_geometry()
    for k in list(me.attributes.keys()):
        if k in at or k == "id" or k[:2] in ("sf", "ea", "sa", "sl", "ra", "rl") or k[:3] in ("sok", "stm", "rok") \
                or k == "elen":
            me.attributes.remove(me.attributes[k])
    me.vertices.add(len(co))
    for k, vals in at.items():
        a = me.attributes.new(k, 'FLOAT', 'POINT')
        if vals:
            a.data.foreach_set("value", vals)
    ids = me.attributes.new("id", 'INT', 'POINT')   # stable per person: motion blur and tracking
    if co:
        ids.data.foreach_set("value", list(range(len(co))))
    me.update()
    ob["people_count"] = len(co)
    ob["people_length"] = round(L, 2)
    ob["people_open"] = not cyclic
    ob["people_stairs_n"] = len(stairs)
    _nodes(ob, [t for t, _ in types], cyclic, ext, stairs, cycles)


def _nodes(ob, types, cyclic=True, ext=0.0, stairs=(), cycles=None):
    p = ob.people_path
    mod = next((m for m in ob.modifiers if m.type == 'NODES' and m.name == "People Path"), None)
    if mod is None:
        mod = ob.modifiers.new("People Path", 'NODES')
    ng = mod.node_group
    if ng is None or ng.users > 1:
        ng = bpy.data.node_groups.new(ob.name + " People", 'GeometryNodeTree')
        ng.interface.new_socket("Geometry", in_out='INPUT', socket_type='NodeSocketGeometry')
        ng.interface.new_socket("Geometry", in_out='OUTPUT', socket_type='NodeSocketGeometry')
        mod.node_group = ng
    nd, ln = ng.nodes, ng.links
    nd.clear()
    gi, go = nd.new('NodeGroupInput'), nd.new('NodeGroupOutput')

    def attr(name):
        a = nd.new('GeometryNodeInputNamedAttribute'); a.data_type = 'FLOAT'; a.inputs['Name'].default_value = name
        return a.outputs['Attribute']

    def op(kind, a, b=None):
        m = nd.new('ShaderNodeMath'); m.operation = kind
        for i, v in enumerate((a, b)):
            if v is None:
                continue
            if isinstance(v, (int, float)):
                m.inputs[i].default_value = v
            else:
                ln.new(v, m.inputs[i])
        return m.outputs[0]

    def vop(kind, a, b=None, scale=None):
        m = nd.new('ShaderNodeVectorMath'); m.operation = kind
        for i, v in enumerate((a, b)):
            if v is None:
                continue
            if isinstance(v, (tuple, list)):
                m.inputs[i].default_value = v
            else:
                ln.new(v, m.inputs[i])
        if scale is not None:
            if isinstance(scale, (int, float)):
                m.inputs['Scale'].default_value = scale
            else:
                ln.new(scale, m.inputs['Scale'])
        return m.outputs['Vector'] if kind not in ('LENGTH', 'DOT_PRODUCT') else m.outputs['Value']

    frame = nd.new('GeometryNodeInputSceneTime').outputs['Frame']
    oi = nd.new('GeometryNodeObjectInfo'); oi.transform_space = 'RELATIVE'; oi.inputs['Object'].default_value = ob.get("people_line") or p.curve
    clen = nd.new('GeometryNodeCurveLength'); ln.new(oi.outputs['Geometry'], clen.inputs[0])
    s0, lat, d, vel = attr("s0"), attr("lat"), attr("dir"), attr("vel")
    d_attr = d
    # foot locking: the frame of the walk shown, and how far the feet have carried the person by
    # then (whole strides plus the progress table within the stride), so planted feet stay put
    rate, off, nfr, kind = attr("rate"), attr("offset"), attr("frames"), attr("kind")
    phase = op('FLOOR', op('ADD', op('MULTIPLY', frame, rate), off))
    idx = op('FLOORED_MODULO', phase, nfr)
    strides = op('FLOOR', op('DIVIDE', phase, nfr))
    prog = None
    for i, t in enumerate(types):
        po = nd.new('GeometryNodeObjectInfo'); po.transform_space = 'ORIGINAL'
        po.inputs['Object'].default_value = progress_of(t)
        si = nd.new('GeometryNodeSampleIndex'); si.data_type = 'FLOAT_VECTOR'; si.domain = 'POINT'
        ln.new(po.outputs['Geometry'], si.inputs['Geometry'])
        ln.new(nd.new('GeometryNodeInputPosition').outputs[0], si.inputs['Value'])
        ln.new(idx, si.inputs['Index'])
        x = nd.new('ShaderNodeSeparateXYZ'); ln.new(si.outputs[0], x.inputs[0])
        mine = op('MULTIPLY', x.outputs['X'], op('COMPARE', kind, float(i)))
        prog = mine if prog is None else op('ADD', prog, mine)
    walked = op('ADD', op('MULTIPLY', strides, attr("stride")), prog if prog is not None else 0.0)
    run = op('ADD', s0, op('MULTIPLY', d, walked))
    # distances are "effort": stairs count longer than they are, so people slow down on them
    elen = attr("elen") if stairs else clen.outputs[0]
    if cyclic:
        e = op('FLOORED_MODULO', run, elen)
    else:
        # open path: walk the curve plus a stretch past each end, then come back in at the other end
        e = op('SUBTRACT', op('FLOORED_MODULO', run, op('ADD', elen, 2 * ext)), ext)
    real = e
    for k in range(2 * len(stairs) + 2 if stairs else 0):
        f = attr("sf%d" % k)
        span = op('DIVIDE', attr("sl%d" % k), f)
        spent = op('MINIMUM', op('MAXIMUM', op('SUBTRACT', e, attr("ea%d" % k)), 0.0), span)
        real = op('SUBTRACT', real, op('MULTIPLY', op('SUBTRACT', 1.0, f), spent))
    if cyclic:
        s = op('FLOORED_MODULO', real, clen.outputs[0])
        past = None
    else:
        s = op('MINIMUM', op('MAXIMUM', real, 0.0), clen.outputs[0])
        past = op('SUBTRACT', real, s)          # < 0 before the start, > 0 after the end
    smp = nd.new('GeometryNodeSampleCurve'); smp.mode = 'LENGTH'
    try:
        smp.use_all_curves = True
    except Exception:
        pass
    ln.new(oi.outputs['Geometry'], smp.inputs['Curves'])
    ln.new(s, smp.inputs['Length'])
    tan = smp.outputs['Tangent']
    flat = nd.new('ShaderNodeSeparateXYZ'); ln.new(tan, flat.inputs[0])
    fcomb = nd.new('ShaderNodeCombineXYZ'); ln.new(flat.outputs['X'], fcomb.inputs['X']); ln.new(flat.outputs['Y'], fcomb.inputs['Y'])
    fwd = vop('NORMALIZE', fcomb.outputs[0])
    side = vop('NORMALIZE', vop('CROSS_PRODUCT', fwd, (0.0, 0.0, 1.0)))
    face = vop('SCALE', fwd, scale=d)       # the way this person walks
    pos = vop('ADD', smp.outputs['Position'], vop('SCALE', side, scale=lat))
    if past is not None:
        pos = vop('ADD', pos, vop('SCALE', fwd, scale=past))
    look = p.look_ahead

    def pick(a, b):
        """Of two signed sidesteps, the larger one."""
        cmp = nd.new('FunctionNodeCompare'); cmp.data_type = 'FLOAT'; cmp.operation = 'GREATER_EQUAL'
        ln.new(op('ABSOLUTE', a), cmp.inputs[0]); ln.new(op('ABSOLUTE', b), cmp.inputs[1])
        sw = nd.new('GeometryNodeSwitch'); sw.input_type = 'FLOAT'
        ln.new(cmp.outputs[0], sw.inputs['Switch']); ln.new(b, sw.inputs['False']); ln.new(a, sw.inputs['True'])
        return sw.outputs[0]

    # 1. people in areas and obstacles: look at a few points ahead so the sidestep starts early,
    #    then check again from the new spot and step further if still too close
    targets = []
    if p.avoid_people:
        oo = nd.new('GeometryNodeObjectInfo'); oo.transform_space = 'RELATIVE'
        oo.inputs['Object'].default_value = refresh_obstacles()
        targets.append((oo.outputs['Geometry'], 'POINTS', True))
    if p.obstacles is not None:
        cc = nd.new('GeometryNodeCollectionInfo'); cc.transform_space = 'RELATIVE'
        cc.inputs['Collection'].default_value = p.obstacles
        rl = nd.new('GeometryNodeRealizeInstances'); ln.new(cc.outputs[0], rl.inputs[0])
        targets.append((rl.outputs[0], 'FACES', False))
    R = p.avoid_distance

    def near(geo, mode, flatten, at_):
        px = nd.new('GeometryNodeProximity'); px.target_element = mode
        ln.new(geo, px.inputs['Target'] if 'Target' in px.inputs else px.inputs[0])
        if flatten:
            fs = nd.new('ShaderNodeSeparateXYZ'); ln.new(at_, fs.inputs[0])
            fc = nd.new('ShaderNodeCombineXYZ'); ln.new(fs.outputs['X'], fc.inputs['X']); ln.new(fs.outputs['Y'], fc.inputs['Y'])
            src = fc.outputs[0]
        else:
            src = at_
        ln.new(src, px.inputs['Source Position'])
        away = vop('SUBTRACT', src, px.outputs['Position'])
        sgn = op('SIGN', op('ADD', vop('DOT_PRODUCT', away, side), op('MULTIPLY', d_attr, 0.05)))
        return vop('LENGTH', away), sgn

    probes = [(0.0, 1.0)] + ([(look * 0.5, 0.85), (look, 0.6)] if look > 0.05 else [])
    for geo, mode, flatten in targets:
        shift = None
        for k, w in probes:
            at_ = pos if k == 0 else vop('ADD', pos, vop('SCALE', face, scale=k))
            dist, sgn = near(geo, mode, flatten, at_)
            amount = op('MULTIPLY', op('MINIMUM', op('MULTIPLY', op('MAXIMUM', op('SUBTRACT', R, dist), 0.0), 1.6), R * 1.5), w)
            one = op('MULTIPLY', sgn, amount)
            shift = one if shift is None else pick(shift, one)
        pos = vop('ADD', pos, vop('SCALE', side, scale=shift))
        dist, _ = near(geo, mode, flatten, pos)
        more = op('MAXIMUM', op('SUBTRACT', R, dist), 0.0)
        keep = op('SIGN', op('ADD', shift, op('MULTIPLY', d_attr, 0.001)))      # further the same way
        pos = vop('ADD', pos, vop('SCALE', side, scale=op('MULTIPLY', keep, more)))
    # 2. oncoming walkers (after their own sidesteps): find the nearest person walking the other
    #    way, just ahead, and both move towards their own side until there is a passing gap
    if p.avoid_walkers and p.direction == 'BOTH':
        base = nd.new('GeometryNodeSetPosition'); ln.new(gi.outputs[0], base.inputs['Geometry']); ln.new(pos, base.inputs['Position'])
        sep = nd.new('GeometryNodeSeparateGeometry'); sep.domain = 'POINT'
        ln.new(base.outputs[0], sep.inputs['Geometry']); ln.new(op('GREATER_THAN', d, 0.0), sep.inputs['Selection'])
        probe = pos      # the oncoming person nearest to us now: the one we are about to meet (or just met)
        found = []
        for other in (sep.outputs['Inverted'], sep.outputs['Selection']):
            sn = nd.new('GeometryNodeSampleNearest'); sn.domain = 'POINT'
            ln.new(other, sn.inputs['Geometry']); ln.new(probe, sn.inputs['Sample Position'])
            si = nd.new('GeometryNodeSampleIndex'); si.data_type = 'FLOAT_VECTOR'; si.domain = 'POINT'
            ln.new(other, si.inputs['Geometry']); ln.new(nd.new('GeometryNodeInputPosition').outputs[0], si.inputs['Value'])
            ln.new(sn.outputs['Index'], si.inputs['Index'])
            found.append(si.outputs[0])
        sw = nd.new('GeometryNodeSwitch'); sw.input_type = 'VECTOR'
        ln.new(op('GREATER_THAN', d, 0.0), sw.inputs['Switch']); ln.new(found[1], sw.inputs['False']); ln.new(found[0], sw.inputs['True'])
        rel = vop('SUBTRACT', sw.outputs[0], pos)
        ahead = vop('DOT_PRODUCT', rel, face)
        across = vop('DOT_PRODUCT', rel, side)
        # strongest when level with each other, fading over the look-ahead distance in front
        # and over a metre once passed
        reach = op('MAXIMUM', op('DIVIDE', ahead, max(look, 0.1)), op('MULTIPLY', ahead, -1.0))
        closeness = op('MAXIMUM', op('SUBTRACT', 1.0, reach), 0.0)
        need = op('MAXIMUM', op('SUBTRACT', p.personal_space, op('ABSOLUTE', across)), 0.0)
        away = op('SIGN', op('ADD', op('MULTIPLY', across, -1.0), op('MULTIPLY', d_attr, 0.02)))
        shift = op('MULTIPLY', op('MULTIPLY', away, op('MULTIPLY', need, 0.5)), closeness)
        pos = vop('ADD', pos, vop('SCALE', side, scale=shift))
    if p.ground is not None:
        import viz_people
        hit, there = viz_people.ground_under(nd, ln, p.ground, pos)
        sw = nd.new('GeometryNodeSwitch'); sw.input_type = 'VECTOR'
        ln.new(hit, sw.inputs['Switch'])
        ln.new(pos, sw.inputs['False']); ln.new(there, sw.inputs['True'])
        pos = sw.outputs[0]
    # stairs: on a flight, people follow the slope of the stairs, and the frame of their stair
    # walk comes from where they are on it, so each foot lands on a tread
    on_stairs, st_sets = None, []
    if stairs:
        import viz_people_stairs as ST

    def table(obj_name, index):
        """Value number `index` of a table object (a row of points; the value is x)."""
        po = nd.new('GeometryNodeObjectInfo'); po.transform_space = 'ORIGINAL'
        po.inputs['Object'].default_value = bpy.data.objects.get(obj_name)
        si = nd.new('GeometryNodeSampleIndex'); si.data_type = 'FLOAT_VECTOR'; si.domain = 'POINT'
        ln.new(po.outputs['Geometry'], si.inputs['Geometry'])
        ln.new(nd.new('GeometryNodeInputPosition').outputs[0], si.inputs['Value'])
        ln.new(index, si.inputs['Index'])
        x = nd.new('ShaderNodeSeparateXYZ'); ln.new(si.outputs[0], x.inputs[0])
        return x.outputs['X']

    def clamp_(v, lo, hi):
        return op('MINIMUM', op('MAXIMUM', v, lo), hi)

    def lookup(cd, cyc):
        """(frame, position) of a stair walk for the walker's place cd on the flight."""
        bs, bn, bc0 = cyc["people_bins_in"]
        bin_in = op('ADD', bs, clamp_(op('FLOOR', op('DIVIDE', op('SUBTRACT', cd, bc0), ST.BIN)), 0.0, bn - 1))
        per = cyc.get("people_periodic")
        if per is None:
            fr = table(cyc["people_table"], bin_in)
            return fr, table(cyc["people_P"], fr)
        pa, m, p0, plen = per
        os_, on, oc0 = cyc["people_bins_out"]
        bin_out = op('ADD', os_, clamp_(op('FLOOR', op('DIVIDE', op('SUBTRACT', cd, oc0), ST.BIN)), 0.0, on - 1))
        before = op('LESS_THAN', cd, p0)
        after = op('GREATER_THAN', cd, oc0 - 1e-6)
        mid = op('MULTIPLY', op('SUBTRACT', 1.0, before), op('SUBTRACT', 1.0, after))
        fr_bin = table(cyc["people_table"], op('ADD', op('MULTIPLY', bin_in, before), op('MULTIPLY', bin_out, op('SUBTRACT', 1.0, before))))
        rel = op('DIVIDE', op('SUBTRACT', cd, p0), plen)
        fr_per = op('ADD', pa, clamp_(op('FLOOR', op('MULTIPLY', op('FRACT', rel), m)), 0.0, m - 1))
        fr = op('ADD', op('MULTIPLY', fr_per, mid), op('MULTIPLY', fr_bin, op('SUBTRACT', 1.0, mid)))
        pv = table(cyc["people_P"], fr)
        pv = op('ADD', pv, op('MULTIPLY', op('MULTIPLY', op('FLOOR', rel), plen), mid))
        return fr, pv

    for i, iv in enumerate(stairs):
        info = iv["info"]
        span = max(iv["b"] - iv["a"], 1e-3)
        dcds = (iv["cb"] - iv["ca"]) / span
        ra, rl = attr("ra%d" % i), attr("rl%d" % i)
        ins = op('MULTIPLY', op('MULTIPLY', op('GREATER_THAN', s, op('SUBTRACT', ra, 1e-4)),
                                op('LESS_THAN', s, op('ADD', op('ADD', ra, rl), 1e-4))), attr("rok%d" % i))
        c = op('ADD', iv["ca"], op('MULTIPLY', op('SUBTRACT', s, iv["a"]), dcds))
        climbs = op('GREATER_THAN', op('MULTIPLY', d_attr, 1.0 if dcds >= 0 else -1.0), 0.0)
        pdir = {}
        for up in (True, False):
            cd = c if up else op('SUBTRACT', info["top"], c)
            frs, pvs, sel_types = None, None, []
            for kk, t in enumerate(types):
                cyc = cycles[i].get((t.name, up))
                sel_types.append(cyc)
                if cyc is None:
                    continue
                fr, pv = lookup(cd, cyc)
                mine = op('COMPARE', kind, float(kk))
                frs = op('MULTIPLY', fr, mine) if frs is None else op('ADD', frs, op('MULTIPLY', fr, mine))
                pvs = op('MULTIPLY', pv, mine) if pvs is None else op('ADD', pvs, op('MULTIPLY', pv, mine))
            if frs is None:
                pdir[up] = (cd, cd)
                continue
            sel = op('MULTIPLY', ins, climbs if up else op('SUBTRACT', 1.0, climbs))
            st_sets.append((sel_types, frs, sel))
            pdir[up] = (cd, pvs)
        # place the walker where its stair frame says (frames step, like walking feet), on the
        # slope of the flight measured from its foot (up) or from the landing (down)
        cd_now = op('ADD', op('MULTIPLY', pdir[True][0], climbs), op('MULTIPLY', pdir[False][0], op('SUBTRACT', 1.0, climbs)))
        pv_now = op('ADD', op('MULTIPLY', pdir[True][1], climbs), op('MULTIPLY', pdir[False][1], op('SUBTRACT', 1.0, climbs)))
        nudge = op('MULTIPLY', op('DIVIDE', op('SUBTRACT', pv_now, cd_now), abs(dcds)), ins)
        pos = vop('ADD', pos, vop('SCALE', face, scale=nudge))
        slope = info["rise"] / info["going"]
        z_up = op('ADD', info["floor"], op('MULTIPLY', pv_now, slope))
        z_dn = op('SUBTRACT', info["floor"] + info["risers"] * info["rise"], op('MULTIPLY', pv_now, slope))
        zst = op('ADD', op('MULTIPLY', z_up, climbs), op('MULTIPLY', z_dn, op('SUBTRACT', 1.0, climbs)))
        pz = nd.new('ShaderNodeSeparateXYZ'); ln.new(pos, pz.inputs[0])
        zz = nd.new('GeometryNodeSwitch'); zz.input_type = 'FLOAT'
        ln.new(op('GREATER_THAN', ins, 0.5), zz.inputs['Switch']); ln.new(pz.outputs['Z'], zz.inputs['False']); ln.new(zst, zz.inputs['True'])
        pc = nd.new('ShaderNodeCombineXYZ')
        ln.new(pz.outputs['X'], pc.inputs['X']); ln.new(pz.outputs['Y'], pc.inputs['Y']); ln.new(zz.outputs[0], pc.inputs['Z'])
        pos = pc.outputs[0]
        on_stairs = ins if on_stairs is None else op('MAXIMUM', on_stairs, ins)
    setp = nd.new('GeometryNodeSetPosition'); ln.new(gi.outputs[0], setp.inputs['Geometry']); ln.new(pos, setp.inputs['Position'])
    al = nd.new('FunctionNodeAlignRotationToVector'); al.axis = 'Y'
    ln.new(face, al.inputs['Vector'])
    import viz_people
    flat_sel = None if on_stairs is None else op('SUBTRACT', 1.0, on_stairs)
    out = viz_people.instance_by_type(nd, ln, setp.outputs[0], types, kind, idx, al.outputs[0], selection=flat_sel)
    if st_sets:
        join = nd.new('GeometryNodeJoinGeometry')
        for st_types, sidx, sel in reversed(st_sets):
            if any(st_types):
                ln.new(viz_people.instance_by_type(nd, ln, setp.outputs[0], st_types, kind, sidx, al.outputs[0], selection=sel),
                       join.inputs[0])
        ln.new(out, join.inputs[0])
        out = join.outputs[0]
    ln.new(out, go.inputs[0])
    for i, n in enumerate(nd):
        n.location = ((i % 8) * 220, -(i // 8) * 260)


def new_path(context, curve, ground=None, auto_walkers=True, limit=8, report=None):
    me = bpy.data.meshes.new(curve.name + " People")
    ob = bpy.data.objects.new(curve.name + " People", me)
    (curve.users_collection[0] if curve.users_collection else context.collection).objects.link(ob)
    ob.people_path.curve = None
    if ground is not None:
        ob.people_path.ground = ground
    types = walker_types()
    if not types and auto_walkers:
        types = auto_walker_types(context, limit, report)
    for t in types:
        w = ob.people_path.walkers.add(); w.collection = t
    ob.people_path.curve = curve      # last: this builds the people
    return ob


def auto_walker_types(context, limit=8, report=None):
    """Walkers from the rigged people in the people folders, each with a suitable walk."""
    import viz_people_browser as B
    import viz_people_retarget as RT
    motions = RT.find_motions()
    # people already in the file were put there to be used; without any, the people folders
    people = B.own_people() or [e for e in B.people() if e["kind"] in ("rigged", "animated") and e["format"] != "max"]
    people = [e for e in people if e["kind"] == "rigged" or "walk" in e["key"].lower()]
    rnd = random.Random(7)
    rnd.shuffle(people)
    out = []
    for e in people:
        if len(out) >= limit:
            break
        m = default_walk(e, motions)
        if m is None:
            continue
        try:
            out.append(make_walker(context, e, m))
        except Exception as ex:
            if report:
                report("%s: %s" % (e["key"], ex))
    return out


def path_of(context):
    ob = context.active_object
    if ob is None:
        return None
    if ob.type == 'MESH' and ob.people_path.curve:
        return ob
    if ob.type == 'CURVE':
        for o in bpy.data.objects:
            if o.type == 'MESH' and o.people_path.curve == ob:
                return o
    return None


# ---------------------------------------------------------------- operators and panel

class PEOPLE_OT_path_new(bpy.types.Operator):
    """Fill the selected curve with people walking along it (in lanes, both ways). A selected mesh
    becomes the ground they walk on"""
    bl_idname = "people.path_new"
    bl_label = "New People Path"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.active_object is not None and context.active_object.type == 'CURVE' and context.mode == 'OBJECT'

    def execute(self, context):
        import time
        curve = context.active_object
        ground = next((o for o in context.selected_objects if o.type == 'MESH'), None)
        msgs = []
        t = time.time()
        ob = new_path(context, curve, ground, report=msgs.append)
        if not ob.people_path.walkers:
            self.report({'WARNING'}, "No walkers: add a rigged person with a walking motion (see Walkers)")
        else:
            self.report({'INFO'}, "%d people on %.0f m (%.1f s)" % (ob.get("people_count", 0), ob.get("people_length", 0), time.time() - t))
        for m in msgs[:3]:
            self.report({'WARNING'}, m)
        for o in context.selected_objects:
            o.select_set(False)
        ob.select_set(True); context.view_layer.objects.active = ob
        return {'FINISHED'}


class PEOPLE_OT_path_add_walker(bpy.types.Operator):
    """Add the person picked in the browser, walking with the chosen motion, to this path"""
    bl_idname = "people.path_add_walker"
    bl_label = "Add Walker"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return path_of(context) is not None

    def execute(self, context):
        import viz_people_browser as B
        import viz_people_retarget as RT
        ob = path_of(context)
        e = B.selected(context)
        if e is None or e["kind"] not in ("rigged", "animated"):
            self.report({'WARNING'}, "Pick a rigged person in the browser"); return {'CANCELLED'}
        m = RT.motion_by_id(context.window_manager.people_motion)
        if m is None or (m["kind"] == "own" or e["format"] == "own") and "walk" not in m["name"].lower() or \
                (m["kind"] == "own" and e["format"] != "own"):
            m = default_walk(e, RT.find_motions())
        if m is None:
            self.report({'WARNING'}, "No walking motion found"); return {'CANCELLED'}
        try:
            col = make_walker(context, e, m)
        except Exception as ex:
            self.report({'ERROR'}, str(ex)); return {'CANCELLED'}
        if not any(w.collection == col for w in ob.people_path.walkers):  # noqa: already there
            w = ob.people_path.walkers.add(); w.collection = col
        rebuild(ob)
        context.view_layer.objects.active = ob
        return {'FINISHED'}


class PEOPLE_OT_path_remove_walker(bpy.types.Operator):
    """Stop using this walker on the path"""
    bl_idname = "people.path_remove_walker"
    bl_label = "Remove Walker"
    bl_options = {'REGISTER', 'UNDO'}
    index: IntProperty()

    def execute(self, context):
        ob = path_of(context)
        if ob and 0 <= self.index < len(ob.people_path.walkers):
            ob.people_path.walkers.remove(self.index)
            rebuild(ob)
        return {'FINISHED'}


class PEOPLE_OT_path_flip(bpy.types.Operator):
    """Turn the walking direction around (with both ways: swap how many walk each way)"""
    bl_idname = "people.path_flip"
    bl_label = "Flip Direction"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        return path_of(context) is not None

    def execute(self, context):
        p = path_of(context).people_path
        if p.direction == 'BOTH':
            p.share_along = 1.0 - p.share_along
        else:
            p.direction = 'AGAINST' if p.direction == 'ALONG' else 'ALONG'
        return {'FINISHED'}


class PEOPLE_OT_path_rebuild(bpy.types.Operator):
    """Place the people again (after editing the curve)"""
    bl_idname = "people.path_rebuild"
    bl_label = "Update"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        ob = path_of(context)
        if ob:
            rebuild(ob)
        return {'FINISHED'}


class VIEW3D_PT_people_paths(bpy.types.Panel):
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "People"
    bl_label = "Paths"
    bl_parent_id = "VIEW3D_PT_people"

    def draw(self, context):
        layout = self.layout
        ob = path_of(context)
        if ob is None:
            layout.operator(PEOPLE_OT_path_new.bl_idname, icon='CURVE_PATH')
            if not (context.active_object and context.active_object.type == 'CURVE'):
                layout.label(text="Select a curve (and the ground)", icon='INFO')
            return
        p = ob.people_path
        layout.label(text="%s: %d people on %.0f m" % (ob.name, ob.get("people_count", 0), ob.get("people_length", 0)), icon='CURVE_PATH')
        col = layout.column(align=True)
        col.prop(p, "curve"); col.prop(p, "ground")
        col = layout.column(align=True)
        col.prop(p, "spacing"); col.prop(p, "lanes"); col.prop(p, "lane_width")
        col = layout.column(align=True)
        row = col.row(align=True)
        row.prop(p, "direction", expand=True)
        if p.direction == 'BOTH':
            col.prop(p, "share_along")
        col.operator(PEOPLE_OT_path_flip.bl_idname, icon='ARROW_LEFTRIGHT')
        col = layout.column(align=True)
        col.prop(p, "speed"); col.prop(p, "speed_var")
        col = layout.column(align=True)
        col.prop(p, "jitter"); col.prop(p, "side_jitter"); col.prop(p, "seed")
        col = layout.column(align=True)
        col.prop(p, "avoid_people"); col.prop(p, "obstacles"); col.prop(p, "avoid_distance")
        row = layout.row(align=True)
        row.prop(p, "use_stairs")
        n = ob.get("people_stairs_n", 0)
        row.label(text=("%d flight%s" % (n, "" if n == 1 else "s")) if n else "", icon='MOD_ARRAY' if n else 'NONE')
        layout.operator("people.mark_stairs", icon='MOD_ARRAY')
        col = layout.column(align=True)
        sub = col.column(align=True); sub.active = p.direction == 'BOTH'
        sub.prop(p, "avoid_walkers"); sub.prop(p, "personal_space")
        col.prop(p, "look_ahead")
        if ob.get("people_open"):
            layout.prop(p, "past_ends")
        box = layout.box()
        box.label(text="Walkers", icon='COMMUNITY')
        for i, w in enumerate(p.walkers):
            row = box.row(align=True)
            c = w.collection
            row.label(text=("%s, %s" % (c.get("people_person", c.name), c.get("people_motion", ""))) if c else "(missing)")
            row.prop(w, "weight", text="")
            row.operator(PEOPLE_OT_path_remove_walker.bl_idname, text="", icon='X').index = i
        box.operator(PEOPLE_OT_path_add_walker.bl_idname, icon='ADD')
        layout.operator(PEOPLE_OT_path_rebuild.bl_idname, icon='FILE_REFRESH')


classes = (PeopleWalkerRef, PeoplePath, PEOPLE_OT_path_new, PEOPLE_OT_path_add_walker, PEOPLE_OT_path_remove_walker,
           PEOPLE_OT_path_flip, PEOPLE_OT_path_rebuild, VIEW3D_PT_people_paths)


def register():
    for c in classes:
        bpy.utils.register_class(c)
    bpy.types.Object.people_path = PointerProperty(type=PeoplePath)


def unregister():
    del bpy.types.Object.people_path
    for c in reversed(classes):
        bpy.utils.unregister_class(c)
