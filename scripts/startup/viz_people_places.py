"""BlenderViz people: areas where people stand, talk in groups and sit.

Pick a mesh (a square, a lobby floor) and press New People Area: it fills with people standing
alone or talking in small groups that face each other, with seats (one object per seat in a
collection) taken by sitting people. Their motions play back and forth so clips that do not
loop show no jump. Walkers on paths step around them (see paths: Avoid).
"""
import math
import random

import bpy
from bpy.props import (BoolProperty, CollectionProperty, EnumProperty, FloatProperty, IntProperty,
                       PointerProperty)
from mathutils import Matrix, Vector

ROLES = (('STAND', "Standing", "Standing alone: idle, waiting, phone, looking around"),
         ('TALK', "Talking", "Talking in groups that face each other"),
         ('SIT', "Sitting", "Sitting on the seats"))
ROLE_WORDS = {"TALK": ("talk", "conversation", "convo"),
              "SIT": ("sit",),
              "STAND": ("idle", "waiting", "stand", "looking", "phone", "crossed arms", "laughing")}
NOT_IDLE = ("walk", "run", "dance", "escalator", "cheer", "pose", "render_default", "money", "moves out", "shop")


def motions_for(role, motions, woman):
    out = []
    for m in motions:
        n = m["name"].lower()
        if m["kind"] != "anima" and m["kind"] not in ("fbx", "bvh"):
            continue
        if any(w in n for w in NOT_IDLE) and role != "SIT":
            continue
        if role != "SIT" and "sit" in n:
            continue
        if role == "STAND" and any(w in n for w in ROLE_WORDS["TALK"]):
            continue
        if not any(w in n for w in ROLE_WORDS[role]):
            continue
        if ("female" in n and not woman) or ("_male" in n and woman):
            continue
        out.append(m)
    return out


def motions_of(entry, role, motions, woman):
    """The motions for a role: a person's own when it brings them, else fitting ones of those found."""
    if entry["format"] == "own":
        import viz_people_retarget as RT
        return [RT.own_motion("Sit" if role == "SIT" else "Stand")]
    return motions_for(role, motions, woman)


# ---------------------------------------------------------------- actors (baked person + idle motion)

def make_actor(context, entry, motion, role, frames=120, step=2):
    import viz_people
    import viz_people_browser as B
    import viz_people_paths as PP
    import viz_people_retarget as RT
    key = "%s|%s|%s" % (entry["id"], motion["id"], role)
    for c in PP.walker_types() + actor_types():
        if c.get("people_actor") == key:
            return c
    col = PP.cache_load(key, "people_actor")
    if col is not None:
        return col
    if motion["kind"] == "own":
        step = max(step, 3)             # slow, small movements: fewer frames do
        same = next((c for c in actor_types() if c["people_actor"].startswith("%s|%s|" % (entry["id"], motion["id"]))), None)
        if same is not None:            # talking uses the standing frames: share them
            col = bpy.data.collections.new(same.name + " " + role.capitalize())
            for o in same.objects:
                col.objects.link(o)
            for k in same.keys():
                col[k] = same[k]
            col["people_actor"], col["people_role"] = key, role
            PP.walkers_root().children.link(col)
            return col
    with PP.bake_scene(context) as ctx:
        return _bake_actor(ctx, entry, motion, role, frames, step, key)


def _bake_actor(context, entry, motion, role, frames, step, key):
    import viz_people
    import viz_people_browser as B
    import viz_people_paths as PP
    import viz_people_retarget as RT
    person = B.get_person(context, entry)
    sc = context.scene
    keep = sc.frame_current
    inst = bpy.data.objects.new("_actor_tmp", None)
    inst.instance_type = 'COLLECTION'; inst.instance_collection = person
    sc.collection.objects.link(inst)
    objs, arm = RT.make_person_real(context, inst)
    body = None
    try:
        if arm is None:
            raise ValueError("%s has no rig" % entry["key"])
        if motion["kind"] == "own":
            act = RT.use_own_motion(arm, motion)
        else:
            src = RT.motion_source(motion)
            a = src.animation_data.action
            s = int(a.frame_range[0])
            e = min(int(a.frame_range[1]), s + (frames - 1) * step)
            act = RT.retarget(src, arm, frames=(s, e), name="%s (%s)" % (motion["name"], entry["key"]))
        skinned = [o for o in objs if o.type == 'MESH' and any(m.type == 'ARMATURE' for m in o.modifiers)]
        if not skinned:
            raise ValueError("%s has no skinned body" % entry["key"])
        body = PP.body_of(entry, skinned)
        col = viz_people.bake_actor(body, arm, act, "%s %s" % (entry["key"][:22], motion["name"][:18]),
                                    frames=frames, step=step, frames_parent=PP.walkers_root(),
                                    facing=RT._facing(arm))
        col["people_actor"] = key
        col["people_role"] = role
        col["people_person"] = entry["key"]
        col["people_motion"] = motion["name"]
        PP.cache_save(key, col)
        return col
    finally:
        if hasattr(body, "free"):
            body.free()
        RT.remove_person(objs)
        sc.frame_set(keep)


def actor_types(role=None):
    import viz_people_paths as PP
    root = bpy.data.collections.get(PP.WALKERS)
    if root is None:
        return []
    return [c for c in root.children if c.get("people_actor") and (role is None or c.get("people_role") == role)]


def auto_actors(context, people_count=6, sitting=True, report=None):
    """A few rigged people from the people folders, each standing and talking, plus sitters."""
    import viz_people_browser as B
    import viz_people_paths as PP
    import viz_people_retarget as RT
    motions = RT.find_motions()
    people = B.own_people() or [e for e in B.people() if e["kind"] == "rigged" and e["format"] != "max"]
    rnd = random.Random(11)
    rnd.shuffle(people)
    out = []
    for i, e in enumerate(people[:people_count]):
        woman = PP.is_woman(e["key"])
        for role in ("STAND", "TALK") + (("SIT",) if sitting and i < 2 else ()):
            cands = motions_of(e, role, motions, woman)
            if not cands:
                continue
            m = cands[rnd.randrange(len(cands))]
            try:
                out.append(make_actor(context, e, m, role))
            except Exception as ex:
                if report:
                    report("%s, %s: %s" % (e["key"], m["name"], ex))
    return out


# ---------------------------------------------------------------- settings

class PeopleActorRef(bpy.types.PropertyGroup):
    collection: PointerProperty(type=bpy.types.Collection)
    weight: FloatProperty(name="Share", default=1.0, min=0.0, soft_max=5.0,
                          update=lambda s, c: _rebuild(s.id_data))


def _upd(self, context):
    _rebuild(self.id_data)


def _rebuild(ob):
    if isinstance(ob, bpy.types.Object) and ob.people_area.area:
        rebuild(ob)


def _mesh_poll(self, ob):
    return ob.type == 'MESH' and not ob.people_area.area and not ob.people_path.curve


class PeopleArea(bpy.types.PropertyGroup):
    area: PointerProperty(name="Area", type=bpy.types.Object, poll=_mesh_poll, update=_upd,
                          description="People stand on the faces of this mesh")
    ground: PointerProperty(name="Ground", type=bpy.types.Object, poll=_mesh_poll, update=_upd,
                            description="Feet are put on this object; none uses the area itself")
    seats: PointerProperty(name="Seats", type=bpy.types.Collection, update=_upd,
                           description="One object per seat: an empty on the seat surface (or on the floor), or the "
                                       "chair itself. A sitting person faces the object's front (-Y)")
    density: FloatProperty(name="Density", default=6.0, min=0.0, soft_max=60.0, update=_upd,
                           description="People per 100 square metres")
    groups: FloatProperty(name="In Groups", default=0.5, min=0.0, max=1.0, subtype='FACTOR', update=_upd,
                          description="Share of people talking in groups")
    group_min: IntProperty(name="Group Size", default=2, min=2, max=8, update=_upd)
    group_max: IntProperty(name="Max", default=4, min=2, max=8, update=_upd)
    spacing: FloatProperty(name="Personal Space", default=0.9, min=0.4, soft_max=3.0, unit='LENGTH', update=_upd,
                           description="Least distance between people who are not in the same group")
    keep_clear: PointerProperty(name="Keep Clear", type=bpy.types.Collection, update=_upd,
                                description="Nobody stands on or against these objects (benches, planters, kiosks)")
    seat_height: FloatProperty(name="Seat Height", default=0.46, min=0.2, max=1.2, unit='LENGTH', update=_upd,
                               description="Seat height for seat markers placed on the floor (a marker higher up is the seat itself)")
    flip_seats: BoolProperty(name="Flip Seats", default=False, update=_upd,
                             description="Sitting people face the seat object's +Y instead of -Y")
    seed: IntProperty(name="Seed", default=1, update=_upd)
    actors: CollectionProperty(type=PeopleActorRef)


# ---------------------------------------------------------------- filling

def _triangles(mesh_ob):
    me = mesh_ob.data
    me.calc_loop_triangles()
    mw = mesh_ob.matrix_world
    tris = []
    for t in me.loop_triangles:
        a, b, c = (mw @ me.vertices[i].co for i in t.vertices)
        area = ((b - a).cross(c - a)).length / 2
        if area > 1e-6:
            tris.append((a, b, c, area))
    return tris


def _sample(tris, total, rnd):
    r = rnd.uniform(0, total)
    for a, b, c, area in tris:
        if r <= area:
            u, v = rnd.random(), rnd.random()
            if u + v > 1:
                u, v = 1 - u, 1 - v
            return a + (b - a) * u + (c - a) * v
        r -= area
    a, b, c, _ = tris[-1]
    return (a + b + c) / 3


def _inside(tris, p):
    """Is the point over the area (seen from above)?"""
    for a, b, c, _ in tris:
        d = (b.x - a.x) * (c.y - a.y) - (c.x - a.x) * (b.y - a.y)
        if abs(d) < 1e-12:
            continue
        u = ((p.x - a.x) * (c.y - a.y) - (c.x - a.x) * (p.y - a.y)) / d
        v = ((b.x - a.x) * (p.y - a.y) - (p.x - a.x) * (b.y - a.y)) / d
        if u >= -1e-6 and v >= -1e-6 and u + v <= 1 + 1e-6:
            return True
    return False


def _on_floor(p, obs):
    """Is the point on the floor: on the world's ground, or on one of the objects?"""
    if abs(p.z) < 0.15:
        return True
    dg = bpy.context.evaluated_depsgraph_get()
    for o in obs:
        if o is None or o.type != 'MESH' or not o.data.polygons:
            continue
        ev = o.evaluated_get(dg)
        inv = ev.matrix_world.inverted_safe()
        a, b = inv @ (p + Vector((0.0, 0.0, 0.15))), inv @ (p - Vector((0.0, 0.0, 0.15)))
        if (b - a).length > 1e-9 and ev.ray_cast(a, (b - a).normalized(), distance=(b - a).length)[0]:
            return True
    return False


def rebuild(ob):
    pa = ob.people_area
    if pa.area is None:
        return
    sc = bpy.context.scene
    tris = _triangles(pa.area)
    total = sum(t[3] for t in tris)
    rnd = random.Random(pa.seed)
    by_role = {r: [] for r, _, _ in ROLES}
    types = []
    for a in pa.actors:
        c = a.collection
        if c is None or a.weight <= 0 or not c.get("people_frames") or c in types:
            continue
        types.append(c)
        by_role.setdefault(c.get("people_role", "STAND"), []).append((len(types) - 1, a.weight))

    def pick(role):
        opts = by_role.get(role) or by_role.get("STAND") or by_role.get("TALK")
        if not opts:
            return None
        r = rnd.uniform(0, sum(w for _, w in opts))
        for i, w in opts:
            if r <= w:
                return i
            r -= w
        return opts[-1][0]
    people = []     # (pos, angle, type index, snap, z offset)
    placed = []     # (pos, radius) for spacing
    count = int(total * pa.density / 100.0) if tris else 0

    boxes = []
    if pa.keep_clear:
        for o in pa.keep_clear.all_objects:
            if o.type in ('MESH', 'CURVE', 'EMPTY') and o.type != 'EMPTY':
                pts = [o.matrix_world @ Vector(c) for c in o.bound_box]
                boxes.append((min(p.x for p in pts), max(p.x for p in pts), min(p.y for p in pts), max(p.y for p in pts)))
    if pa.seats:     # seats keep their space too
        for s_ in pa.seats.all_objects:
            placed.append((s_.matrix_world.translation.copy(), 0.45))

    def free(p, r):
        for x0, x1, y0, y1 in boxes:
            if x0 - r - 0.1 <= p.x <= x1 + r + 0.1 and y0 - r - 0.1 <= p.y <= y1 + r + 0.1:
                return False
        return all((Vector((p.x - q.x, p.y - q.y))).length >= r + rq for q, rq in placed)
    n_group_people = int(count * pa.groups)
    tries = 0
    while n_group_people >= pa.group_min and tries < 400:
        tries += 1
        k = rnd.randint(pa.group_min, max(pa.group_min, pa.group_max))
        k = min(k, n_group_people)
        radius = 0.42 + 0.11 * k
        c = _sample(tris, total, rnd)
        if not free(c, radius + 0.45):
            continue
        spots = []
        a0 = rnd.uniform(0, 2 * math.pi)
        for j in range(k):
            ang = a0 + 2 * math.pi * j / k + rnd.uniform(-0.25, 0.25)
            p = c + Vector((math.cos(ang), math.sin(ang), 0)) * radius * rnd.uniform(0.9, 1.1)
            if not _inside(tris, p) or not free(p, 0.3):
                break
            look = math.atan2(c.y - p.y, c.x - p.x) + rnd.uniform(-0.2, 0.2)
            spots.append((p, look))
        if len(spots) < k:
            continue
        for p, look in spots:
            t = pick("TALK")
            if t is not None:
                people.append((p, look, t, 1.0, 0.0))
        placed.append((c, radius + 0.45))
        n_group_people -= k
    singles = count - len(people)
    tries = 0
    while singles > 0 and tries < count * 30 + 50:
        tries += 1
        p = _sample(tris, total, rnd)
        if not free(p, pa.spacing / 2):
            continue
        t = pick("STAND")
        if t is None:
            break
        people.append((p, rnd.uniform(-math.pi, math.pi), t, 1.0, 0.0))
        placed.append((p, pa.spacing / 2))
        singles -= 1
    # seats
    if pa.seats:
        for s in sorted(pa.seats.all_objects, key=lambda o: o.name):
            t = pick("SIT") if by_role.get("SIT") else None
            if t is None:
                break
            mw = s.matrix_world
            front = mw.to_3x3() @ Vector((0, 1 if pa.flip_seats else -1, 0))
            front.z = 0
            look = math.atan2(front.y, front.x) if front.length > 1e-6 else 0.0
            seat_z = mw.translation.z
            if s.type == 'MESH':
                top = max((mw @ v.co).z for v in s.data.vertices) if s.data.vertices else seat_z
                seat_z = top if top - mw.translation.z < 1.2 else mw.translation.z + pa.seat_height
            elif _on_floor(mw.translation, (pa.ground, pa.area)):      # a marker on the floor: the seat is seat height above it
                seat_z = mw.translation.z + pa.seat_height
            # otherwise the marker is the seat surface itself
            sit = types[t].get("people_hip_z", 0.55) - 0.09   # seat surface in the baked person
            spot = mw.translation.copy(); spot.z = 0.0      # the height comes from the z offset alone
            people.append((spot, look, t, 0.0, seat_z - sit))
    # write the points
    fps = sc.render.fps / sc.render.fps_base
    me = ob.data
    me.clear_geometry()
    me.vertices.add(len(people))
    if people:
        me.vertices.foreach_set("co", [c for p in people for c in (p[0].x, p[0].y, p[0].z)])
    vals = {"look": [], "kind": [], "snap": [], "zoff": [], "frames": [], "rate": [], "offset": []}
    for p, look, t, snap, zoff in people:
        c = types[t]
        n = c["people_frames"]
        vals["look"].append(look - math.pi / 2)       # baked people face +Y
        vals["kind"].append(float(t)); vals["snap"].append(snap); vals["zoff"].append(zoff)
        vals["frames"].append(float(n))
        vals["rate"].append(rnd.uniform(0.9, 1.1) / c.get("people_step", 1))
        vals["offset"].append(rnd.uniform(0, 2 * n - 2))
    for k, v in vals.items():
        a = me.attributes.get(k) or me.attributes.new(k, 'FLOAT', 'POINT')
        if v:
            a.data.foreach_set("value", v)
    ids = me.attributes.get("id") or me.attributes.new("id", 'INT', 'POINT')
    if people:
        ids.data.foreach_set("value", list(range(len(people))))
    me.update()
    ob["people_count"] = len(people)
    ob["people_area_m2"] = round(total, 1)
    _nodes(ob, types)
    try:
        import viz_people_paths as PP
        PP.refresh_obstacles()
    except Exception:
        pass


def _nodes(ob, types):
    pa = ob.people_area
    mod = next((m for m in ob.modifiers if m.type == 'NODES' and m.name == "People Area"), None)
    if mod is None:
        mod = ob.modifiers.new("People Area", 'NODES')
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
    frame = nd.new('GeometryNodeInputSceneTime').outputs['Frame']
    pos = nd.new('GeometryNodeInputPosition').outputs[0]
    import viz_people
    hit, there = viz_people.ground_under(nd, ln, pa.ground or pa.area, pos)
    snap = attr("snap")
    use = nd.new('FunctionNodeCompare'); use.data_type = 'FLOAT'; use.operation = 'GREATER_THAN'
    ln.new(snap, use.inputs['A']); use.inputs['B'].default_value = 0.5
    both = nd.new('FunctionNodeBooleanMath'); both.operation = 'AND'
    ln.new(use.outputs['Result'], both.inputs[0]); ln.new(hit, both.inputs[1])
    sw = nd.new('GeometryNodeSwitch'); sw.input_type = 'VECTOR'
    ln.new(both.outputs[0], sw.inputs['Switch']); ln.new(pos, sw.inputs['False']); ln.new(there, sw.inputs['True'])
    zoff = nd.new('ShaderNodeCombineXYZ'); ln.new(attr("zoff"), zoff.inputs['Z'])
    final = nd.new('ShaderNodeVectorMath'); final.operation = 'ADD'
    ln.new(sw.outputs[0], final.inputs[0]); ln.new(zoff.outputs[0], final.inputs[1])
    setp = nd.new('GeometryNodeSetPosition'); ln.new(gi.outputs[0], setp.inputs['Geometry']); ln.new(final.outputs[0], setp.inputs['Position'])
    rot = nd.new('ShaderNodeCombineXYZ'); ln.new(attr("look"), rot.inputs['Z'])
    e2r = nd.new('FunctionNodeEulerToRotation'); ln.new(rot.outputs[0], e2r.inputs[0])
    # ping-pong through the baked frames: 0 1 2 .. n-1 n-2 .. 1 0 1 ..
    n1 = op('SUBTRACT', attr("frames"), 1.0)
    t = op('FLOORED_MODULO', op('FLOOR', op('ADD', op('MULTIPLY', frame, attr("rate")), attr("offset"))),
           op('MAXIMUM', op('MULTIPLY', n1, 2.0), 1.0))
    idx = op('SUBTRACT', n1, op('ABSOLUTE', op('SUBTRACT', t, n1)))
    ln.new(viz_people.instance_by_type(nd, ln, setp.outputs[0], types, attr("kind"), idx, e2r.outputs[0]), go.inputs[0])
    for i, n in enumerate(nd):
        n.location = ((i % 8) * 220, -(i // 8) * 260)


def new_area(context, mesh, ground=None, seats=None, auto=True, report=None):
    me = bpy.data.meshes.new(mesh.name + " People")
    ob = bpy.data.objects.new(mesh.name + " People", me)
    (mesh.users_collection[0] if mesh.users_collection else context.collection).objects.link(ob)
    if ground is not None:
        ob.people_area.ground = ground
    if seats is not None:
        ob.people_area.seats = seats
    types = actor_types()
    if not types and auto:
        types = auto_actors(context, report=report)
    for t in types:
        a = ob.people_area.actors.add(); a.collection = t
    ob.people_area.area = mesh          # last: this fills the area
    return ob


def area_of(context):
    ob = context.active_object
    if ob is None:
        return None
    if ob.type == 'MESH' and ob.people_area.area:
        return ob
    for o in bpy.data.objects:
        if o.type == 'MESH' and o.people_area.area == ob:
            return o
    return None


# ---------------------------------------------------------------- operators and panel

class PEOPLE_OT_area_new(bpy.types.Operator):
    """Fill the selected mesh with people standing, talking in groups and (with a seats collection)
    sitting"""
    bl_idname = "people.area_new"
    bl_label = "New People Area"
    bl_options = {'REGISTER', 'UNDO'}

    @classmethod
    def poll(cls, context):
        ob = context.active_object
        return ob is not None and ob.type == 'MESH' and context.mode == 'OBJECT' and not ob.people_area.area \
            and not ob.people_path.curve

    def execute(self, context):
        import time
        t = time.time()
        msgs = []
        ob = new_area(context, context.active_object, report=msgs.append)
        for m in msgs[:3]:
            self.report({'WARNING'}, m)
        self.report({'INFO'}, "%d people on %.0f m² (%.1f s)" % (ob.get("people_count", 0), ob.get("people_area_m2", 0), time.time() - t))
        for o in context.selected_objects:
            o.select_set(False)
        ob.select_set(True); context.view_layer.objects.active = ob
        return {'FINISHED'}


class PEOPLE_OT_area_add_actor(bpy.types.Operator):
    """Add the person picked in the browser, doing the chosen motion, to this area"""
    bl_idname = "people.area_add_actor"
    bl_label = "Add Person"
    bl_options = {'REGISTER', 'UNDO'}
    role: EnumProperty(items=ROLES, name="Role")

    @classmethod
    def poll(cls, context):
        return area_of(context) is not None

    def execute(self, context):
        import viz_people_browser as B
        import viz_people_paths as PP
        import viz_people_retarget as RT
        ob = area_of(context)
        e = B.selected(context)
        if e is None or e["kind"] not in ("rigged", "animated"):
            self.report({'WARNING'}, "Pick a rigged person in the browser"); return {'CANCELLED'}
        m = RT.motion_by_id(context.window_manager.people_motion)
        if e["format"] == "own" and (m is None or not motions_for(self.role, [m], PP.is_woman(e["key"]))) or \
                m is not None and m["kind"] == "own" and e["format"] != "own":
            m = next(iter(motions_of(e, self.role, RT.find_motions(), PP.is_woman(e["key"]))), None)
        if m is None:
            self.report({'WARNING'}, "Choose a motion"); return {'CANCELLED'}
        try:
            col = make_actor(context, e, m, self.role)
        except Exception as ex:
            self.report({'ERROR'}, str(ex)); return {'CANCELLED'}
        if not any(a.collection == col for a in ob.people_area.actors):
            a = ob.people_area.actors.add(); a.collection = col
        rebuild(ob)
        context.view_layer.objects.active = ob
        return {'FINISHED'}


class PEOPLE_OT_area_remove_actor(bpy.types.Operator):
    """Stop using this person in the area"""
    bl_idname = "people.area_remove_actor"
    bl_label = "Remove"
    bl_options = {'REGISTER', 'UNDO'}
    index: IntProperty()

    def execute(self, context):
        ob = area_of(context)
        if ob and 0 <= self.index < len(ob.people_area.actors):
            ob.people_area.actors.remove(self.index)
            rebuild(ob)
        return {'FINISHED'}


class PEOPLE_OT_area_rebuild(bpy.types.Operator):
    """Place the people again (after editing the area or moving seats)"""
    bl_idname = "people.area_rebuild"
    bl_label = "Update"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        ob = area_of(context)
        if ob:
            rebuild(ob)
        return {'FINISHED'}


class VIEW3D_PT_people_areas(bpy.types.Panel):
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "People"
    bl_label = "Areas"
    bl_parent_id = "VIEW3D_PT_people"

    def draw(self, context):
        layout = self.layout
        ob = area_of(context)
        if ob is None:
            layout.operator(PEOPLE_OT_area_new.bl_idname, icon='MOD_PARTICLES')
            if not (context.active_object and context.active_object.type == 'MESH'):
                layout.label(text="Select a mesh to fill", icon='INFO')
            return
        pa = ob.people_area
        layout.label(text="%s: %d people on %.0f m²" % (ob.name, ob.get("people_count", 0), ob.get("people_area_m2", 0)),
                     icon='MOD_PARTICLES')
        col = layout.column(align=True)
        col.prop(pa, "area"); col.prop(pa, "ground"); col.prop(pa, "seats"); col.prop(pa, "keep_clear")
        col = layout.column(align=True)
        col.prop(pa, "density"); col.prop(pa, "spacing")
        col = layout.column(align=True)
        col.prop(pa, "groups")
        row = col.row(align=True); row.prop(pa, "group_min"); row.prop(pa, "group_max")
        col = layout.column(align=True)
        col.prop(pa, "seat_height"); col.prop(pa, "flip_seats"); col.prop(pa, "seed")
        box = layout.box()
        box.label(text="People", icon='COMMUNITY')
        for i, a in enumerate(pa.actors):
            c = a.collection
            row = box.row(align=True)
            role = dict((r, n) for r, n, _ in ROLES).get(c.get("people_role", "STAND"), "") if c else ""
            row.label(text=("%s: %s, %s" % (role, c.get("people_person", c.name), c.get("people_motion", ""))) if c else "(missing)")
            row.prop(a, "weight", text="")
            row.operator(PEOPLE_OT_area_remove_actor.bl_idname, text="", icon='X').index = i
        row = box.row(align=True)
        for r, n, _ in ROLES:
            row.operator(PEOPLE_OT_area_add_actor.bl_idname, text=n).role = r
        layout.operator(PEOPLE_OT_area_rebuild.bl_idname, icon='FILE_REFRESH')


classes = (PeopleActorRef, PeopleArea, PEOPLE_OT_area_new, PEOPLE_OT_area_add_actor, PEOPLE_OT_area_remove_actor,
           PEOPLE_OT_area_rebuild, VIEW3D_PT_people_areas)


def register():
    for c in classes:
        bpy.utils.register_class(c)
    bpy.types.Object.people_area = PointerProperty(type=PeopleArea)


def unregister():
    del bpy.types.Object.people_area
    for c in reversed(classes):
        bpy.utils.unregister_class(c)
