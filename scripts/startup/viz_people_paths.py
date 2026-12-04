"""BlenderViz people: walkers on paths.

Draw a curve, press New People Path, and it fills with people walking both ways in lanes. Every
person in a lane walks at the lane's speed, with their step rate matched to it, so feet keep their
footing and nobody walks through the person ahead. People stay on a ground object (slopes, steps)
when one is set. Walkers are baked once (person + walking motion) and shared by all paths.
"""
import math
import random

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


def make_walker(context, entry, motion):
    """Bake a person walking with a motion; reused when it exists. Returns the frames collection."""
    import viz_people
    import viz_people_browser as B
    import viz_people_retarget as RT
    key = "%s|%s" % (entry["id"], motion["id"])
    for c in walker_types():
        if c.get("people_walker") == key:
            return c
    person = B.get_person(context, entry)
    sc = context.scene
    keep_frame = sc.frame_current
    inst = bpy.data.objects.new("_walker_tmp", None)
    inst.instance_type = 'COLLECTION'; inst.instance_collection = person
    sc.collection.objects.link(inst)
    objs, arm = RT.make_person_real(context, inst)
    try:
        if arm is None:
            raise ValueError("%s has no rig" % entry["key"])
        act = RT.apply_motion(context, arm, motion, loop=False)
        skinned = [o for o in objs if o.type == 'MESH' and any(m.type == 'ARMATURE' for m in o.modifiers)]
        if not skinned:
            raise ValueError("%s has no skinned body" % entry["key"])
        body = max(skinned, key=lambda o: len(o.data.vertices))
        col, n, speed = viz_people.bake_cycle(body, arm, act, "%s %s" % (entry["key"][:24], motion["name"][:16]),
                                              frames_parent=walkers_root())
        if speed < 0.2:
            raise ValueError("%s does not walk (%.2f m/s)" % (motion["name"], speed))
        col["people_walker"] = key
        col["people_person"] = entry["key"]
        col["people_motion"] = motion["name"]
        return col
    finally:
        for o in objs:
            data = o.data if o.type == 'ARMATURE' else None
            bpy.data.objects.remove(o)
            if data is not None and data.users == 0:
                bpy.data.armatures.remove(data)
        sc.frame_set(keep_frame)


def default_walk(entry, motions):
    """A walking motion for the person: its own when it is a walking person, else a walk suited
    to a woman or a man from the motions found."""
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


def curve_length(curve):
    dg = bpy.context.evaluated_depsgraph_get()
    ev = curve.evaluated_get(dg)
    me = ev.to_mesh()
    mw = curve.matrix_world
    L = sum(((mw @ me.vertices[e.vertices[1]].co) - (mw @ me.vertices[e.vertices[0]].co)).length for e in me.edges)
    ev.to_mesh_clear()
    return L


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
    L = curve_length(p.curve)
    rnd = random.Random(p.seed)
    co, at = [], {k: [] for k in ("s0", "lat", "dir", "vel", "frames", "kind", "rate", "offset")}
    if types and L > 0.1:
        total_w = sum(w for _, w in types)
        full = max(1, int(L / p.spacing))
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
                    s0 = (k + 0.5 + rnd.uniform(-0.5, 0.5) * p.jitter) * L / max(per_lane, 1)
                    co.append((0, 0, 0))
                    at["s0"].append(s0)
                    at["lat"].append(lat + rnd.uniform(-p.side_jitter, p.side_jitter))
                    at["dir"].append(float(d))
                    at["vel"].append(v / fps)
                    at["frames"].append(float(t["people_frames"]))
                    at["kind"].append(float(ti))
                    at["rate"].append(max(0.7, min(1.4, v / max(nat, 0.1))))
                    at["offset"].append(rnd.uniform(0, t["people_frames"]))
    old = bpy.data.collections.get(ob.name + " Frames")   # left by earlier versions
    if old is not None:
        bpy.data.collections.remove(old)
    me = ob.data
    me.clear_geometry()
    for k in list(me.attributes.keys()):
        if k in at or k == "id":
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
    _nodes(ob, [t for t, _ in types])


def _nodes(ob, types):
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
    oi = nd.new('GeometryNodeObjectInfo'); oi.transform_space = 'RELATIVE'; oi.inputs['Object'].default_value = p.curve
    clen = nd.new('GeometryNodeCurveLength'); ln.new(oi.outputs['Geometry'], clen.inputs[0])
    s0, lat, d, vel = attr("s0"), attr("lat"), attr("dir"), attr("vel")
    d_attr = d
    s = op('FLOORED_MODULO', op('ADD', s0, op('MULTIPLY', op('MULTIPLY', d, vel), frame)), clen.outputs[0])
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
    pos = vop('ADD', smp.outputs['Position'], vop('SCALE', side, scale=lat))
    # step aside around people in areas and around obstacles: the closer, the further aside,
    # away from the obstacle (or, head-on, towards the walker's own side of the path)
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
    for geo, mode, flat in targets:
        px = nd.new('GeometryNodeProximity'); px.target_element = mode
        ln.new(geo, px.inputs['Target'] if 'Target' in px.inputs else px.inputs[0])
        if flat:
            fs = nd.new('ShaderNodeSeparateXYZ'); ln.new(pos, fs.inputs[0])
            fc = nd.new('ShaderNodeCombineXYZ'); ln.new(fs.outputs['X'], fc.inputs['X']); ln.new(fs.outputs['Y'], fc.inputs['Y'])
            src = fc.outputs[0]
        else:
            src = pos
        ln.new(src, px.inputs['Source Position'])
        away = vop('SUBTRACT', src, px.outputs['Position'])
        dist = vop('LENGTH', away)
        amount = op('MINIMUM', op('MULTIPLY', op('MAXIMUM', op('SUBTRACT', R, dist), 0.0), 1.6), R * 1.2)
        s_ = op('ADD', vop('DOT_PRODUCT', away, side), op('MULTIPLY', d_attr, 0.05))
        sgn = op('SIGN', s_)
        pos = vop('ADD', pos, vop('SCALE', side, scale=op('MULTIPLY', sgn, amount)))
    if p.ground is not None:
        og = nd.new('GeometryNodeObjectInfo'); og.transform_space = 'RELATIVE'; og.inputs['Object'].default_value = p.ground
        rc = nd.new('GeometryNodeRaycast')
        ln.new(og.outputs['Geometry'], rc.inputs['Target Geometry'])
        ln.new(vop('ADD', pos, (0.0, 0.0, 50.0)), rc.inputs['Source Position'])
        rc.inputs['Ray Direction'].default_value = (0.0, 0.0, -1.0)
        rc.inputs['Ray Length'].default_value = 500.0
        sw = nd.new('GeometryNodeSwitch'); sw.input_type = 'VECTOR'
        ln.new(rc.outputs['Is Hit'], sw.inputs['Switch'])
        ln.new(pos, sw.inputs['False']); ln.new(rc.outputs['Hit Position'], sw.inputs['True'])
        pos = sw.outputs[0]
    setp = nd.new('GeometryNodeSetPosition'); ln.new(gi.outputs[0], setp.inputs['Geometry']); ln.new(pos, setp.inputs['Position'])
    face = vop('SCALE', fwd, scale=d)
    al = nd.new('FunctionNodeAlignRotationToVector'); al.axis = 'Y'
    ln.new(face, al.inputs['Vector'])
    rate, off, nfr, kind = attr("rate"), attr("offset"), attr("frames"), attr("kind")
    idx = op('FLOORED_MODULO', op('FLOOR', op('ADD', op('MULTIPLY', frame, rate), off)), nfr)
    import viz_people
    ln.new(viz_people.instance_by_type(nd, ln, setp.outputs[0], types, kind, idx, al.outputs[0]), go.inputs[0])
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
    people = [e for e in B.people() if e["kind"] in ("rigged", "animated") and e["format"] != "max"]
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
        m = RT._motions["by_id"].get(context.window_manager.people_motion) or default_walk(e, RT.find_motions())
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
