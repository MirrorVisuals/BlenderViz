"""BlenderViz people: import people from libraries (Anima .y files for now) and their motion clips."""
import array
import math
import os

import bpy
import bmesh
from bpy.props import EnumProperty, StringProperty, BoolProperty
from mathutils import Matrix, Quaternion, Vector

import anima_y
import numpy as np

# Anima files are Y-up; Blender is Z-up.
Y_UP = Matrix.Rotation(math.radians(90.0), 4, 'X')
FPS_CLIP = 30.0


def ground_under(nd, ln, ground, pos):
    """Nodes that find the ground (an object) under points: (is there any, where). First the floor
    just below head height, so that people inside a building stay on their own floor; where there is
    none, the highest ground (a hill above the points)."""
    og = nd.new('GeometryNodeObjectInfo')
    og.transform_space = 'RELATIVE'
    og.inputs['Object'].default_value = ground
    rays = []
    for above in (1.7, 50.0):
        rc = nd.new('GeometryNodeRaycast')
        ln.new(og.outputs['Geometry'], rc.inputs['Target Geometry'])
        up = nd.new('ShaderNodeVectorMath')
        up.operation = 'ADD'
        ln.new(pos, up.inputs[0])
        up.inputs[1].default_value = (0.0, 0.0, above)
        ln.new(up.outputs[0], rc.inputs['Source Position'])
        rc.inputs['Ray Direction'].default_value = (0.0, 0.0, -1.0)
        rc.inputs['Ray Length'].default_value = 500.0
        rays.append(rc)
    near, far = rays
    # From inside a solid (a hill) the first hit is its underside: that is no floor.
    nz = nd.new('ShaderNodeSeparateXYZ')
    ln.new(near.outputs['Hit Normal'], nz.inputs[0])
    top = nd.new('FunctionNodeCompare')
    top.data_type = 'FLOAT'
    top.operation = 'GREATER_THAN'
    ln.new(nz.outputs['Z'], top.inputs['A'])
    top.inputs['B'].default_value = 0.0
    floor = nd.new('FunctionNodeBooleanMath')
    floor.operation = 'AND'
    ln.new(near.outputs['Is Hit'], floor.inputs[0])
    ln.new(top.outputs['Result'], floor.inputs[1])
    hit = nd.new('FunctionNodeBooleanMath')
    hit.operation = 'OR'
    ln.new(floor.outputs[0], hit.inputs[0])
    ln.new(far.outputs['Is Hit'], hit.inputs[1])
    sw = nd.new('GeometryNodeSwitch')
    sw.input_type = 'VECTOR'
    ln.new(floor.outputs[0], sw.inputs['Switch'])
    ln.new(far.outputs['Hit Position'], sw.inputs['False'])
    ln.new(near.outputs['Hit Position'], sw.inputs['True'])
    return hit.outputs[0], sw.outputs[0]


def _cache_dir(name):
    path = bpy.utils.user_resource('DATAFILES', path=os.path.join("blenderviz_people", name), create=True)
    return path


# ---------------------------------------------------------------- materials

def _texture_sets(y, size):
    """{part: {"D": name, "N": name, "S": name}} plus colour variants [names] from one .y file.

    Each map is taken at the requested size when the file has it there, else at the nearest size
    it does have (hair maps, for one, often exist only at full size)."""
    order = [size] + [s for s in ("render", "2048", "1024", "512") if s != size]
    sets, variants = {}, {}
    for n in y.names:
        folder, _, file = n.rpartition("/")
        if folder not in order or not file:
            continue
        rank = order.index(folder)
        base = os.path.splitext(file)[0]
        if base[:1] == "v" and base[1:6].isdigit():
            key = base[:6]
            if key not in variants or rank < variants[key][0]:
                variants[key] = (rank, n)
            continue
        if base[:1] == "m" and base[1:6].isdigit() or base.endswith("-source"):
            continue
        head, _, role = base.rpartition("-")
        if role not in ("D", "N", "S"):
            continue
        part = head.rpartition("-")[2].lower()
        slot = sets.setdefault(part, {})
        if role not in slot or rank < slot[role][0]:
            slot[role] = (rank, n)
    sets = {p: {r: v[1] for r, v in roles.items()} for p, roles in sets.items()}
    return sets, [variants[k][1] for k in sorted(variants)]


def _part_for(material, sets):
    low = material.lower()
    for part in sets:
        if part in low:
            return part
    if any(k in low for k in ("eye", "mouth", "teeth")) and "head" in sets:
        return "head"
    if "body" in sets:
        return "body"
    return next(iter(sets), None)


def _image(y, name, folder):
    path = os.path.join(folder, name.replace("/", "_"))
    if not os.path.exists(path):
        with open(path, "wb") as f:
            f.write(y.read(name))
    img = bpy.data.images.load(path, check_existing=True)
    return img


def _material(y, mat_name, sets, variants, folder, variant=0, owner=""):
    part_name = mat_name
    if owner and not mat_name.lower().startswith(owner.lower()[:7]):
        mat_name = "%s_%s" % (owner, mat_name)   # some files use bare names such as "Hair"
    if variants and "cloth" in mat_name.lower():
        mat_name = "%s_v%d" % (mat_name, variant % len(variants) + 1)
    mat = bpy.data.materials.get(mat_name)
    if mat:
        return mat
    mat = bpy.data.materials.new(mat_name)
    nt = mat.node_tree
    bsdf = nt.nodes["Principled BSDF"]
    bsdf.inputs["Roughness"].default_value = 0.6
    part = _part_for(part_name, sets)
    tex = dict(sets.get(part, {}))
    if variants and "cloth" in mat_name.lower():
        tex["D"] = variants[variant % len(variants)]
    x = -700
    if "D" in tex:
        n = nt.nodes.new("ShaderNodeTexImage"); n.image = _image(y, tex["D"], folder); n.location = (x, 300)
        nt.links.new(n.outputs["Color"], bsdf.inputs["Base Color"])
        if "hair" in mat_name.lower() and tex["D"].lower().endswith(".png"):
            nt.links.new(n.outputs["Alpha"], bsdf.inputs["Alpha"])
    if "N" in tex:
        n = nt.nodes.new("ShaderNodeTexImage"); n.image = _image(y, tex["N"], folder); n.location = (x, -300)
        n.image.colorspace_settings.name = "Non-Color"
        nm = nt.nodes.new("ShaderNodeNormalMap"); nm.location = (x + 300, -300)
        nt.links.new(n.outputs["Color"], nm.inputs["Color"]); nt.links.new(nm.outputs["Normal"], bsdf.inputs["Normal"])
    if "S" in tex:
        n = nt.nodes.new("ShaderNodeTexImage"); n.image = _image(y, tex["S"], folder); n.location = (x, 0)
        n.image.colorspace_settings.name = "Non-Color"
        r = nt.nodes.new("ShaderNodeMapRange"); r.location = (x + 300, 0)
        r.inputs["To Min"].default_value = 0.85; r.inputs["To Max"].default_value = 0.35
        nt.links.new(n.outputs["Color"], r.inputs["Value"]); nt.links.new(r.outputs["Result"], bsdf.inputs["Roughness"])
    return mat


# ---------------------------------------------------------------- mesh

def _build_mesh(name, m):
    geo = m.shared
    subs = m.submeshes
    if geo is None:  # each submesh has its own vertices: merge them into one list
        pos, nor, uv, offsets = [], [], [], []
        for s in subs:
            offsets.append(len(pos))
            g = s.geometry
            pos += g.attribute(anima_y.SEM_POSITION)
            nor += g.attribute(anima_y.SEM_NORMAL) or [(0, 1, 0)] * g.count
            uv += [t[:2] for t in g.attribute(anima_y.SEM_TEXCOORD)] if g.attribute(anima_y.SEM_TEXCOORD) else [(0, 0)] * g.count
    else:
        pos = geo.attribute(anima_y.SEM_POSITION)
        nor = geo.attribute(anima_y.SEM_NORMAL) or [(0, 1, 0)] * geo.count
        t = geo.attribute(anima_y.SEM_TEXCOORD)
        uv = [c[:2] for c in t] if t else [(0, 0)] * geo.count
        offsets = [0] * len(subs)
    faces, mat_index = [], []
    for si, s in enumerate(subs):
        o = offsets[si]; ix = s.indices
        for k in range(0, len(ix) - 2, 3):
            faces.append((ix[k] + o, ix[k + 1] + o, ix[k + 2] + o)); mat_index.append(si)
    me = bpy.data.meshes.new(name)
    me.from_pydata([(p[0], -p[2], p[1]) for p in pos], [], faces)
    me.polygons.foreach_set("material_index", mat_index)
    uvl = me.uv_layers.new(name="UVMap")
    corner_v = [0] * len(me.loops); me.loops.foreach_get("vertex_index", corner_v)
    flat = []
    for v in corner_v:
        u = uv[v]; flat += (u[0], 1.0 - u[1])
    uvl.data.foreach_set("uv", flat)
    ov = me.attributes.new("ogre_v", 'INT', 'CORNER'); ov.data.foreach_set("value", corner_v)
    me.shade_smooth()
    # weld seam duplicates so the surface is connected (UVs live on corners, so they survive)
    bm = bmesh.new(); bm.from_mesh(me)
    bmesh.ops.remove_doubles(bm, verts=bm.verts, dist=1e-5)
    bm.to_mesh(me); bm.free()
    corner_v = [0] * len(me.loops); me.attributes["ogre_v"].data.foreach_get("value", corner_v)
    me.normals_split_custom_set([(nor[v][0], -nor[v][2], nor[v][1]) for v in corner_v])
    me.attributes.remove(me.attributes["ogre_v"])
    return me, pos


def _weld_map(me, pos):
    """Original OGRE vertex index -> Blender vertex index after welding (matched by position)."""
    lookup = {}
    for v in me.vertices:
        lookup[(round(v.co.x, 5), round(v.co.y, 5), round(v.co.z, 5))] = v.index
    return [lookup.get((round(p[0], 5), round(-p[2], 5), round(p[1], 5))) for p in pos]


# ---------------------------------------------------------------- skeleton

def _bind_world(skel):
    world = {}

    def get(h):
        if h in world:
            return world[h]
        b = skel.bones[h]
        local = Matrix.Translation(Vector(b.pos)) @ Quaternion(b.rot).to_matrix().to_4x4()
        world[h] = (get(b.parent) @ local) if b.parent is not None and b.parent in skel.bones else local
        return world[h]

    for h in skel.bones:
        get(h)
    return world


def _build_armature(name, skel, collection):
    arm = bpy.data.armatures.new(name)
    ob = bpy.data.objects.new(name, arm); collection.objects.link(ob)
    world = _bind_world(skel)
    children = {}
    for b in skel.bones.values():
        if b.parent is not None:
            children.setdefault(b.parent, []).append(b.handle)
    view = bpy.context.view_layer
    prev = view.objects.active
    view.objects.active = ob
    bpy.ops.object.mode_set(mode='EDIT')
    ebs = {}
    for h, b in skel.bones.items():
        eb = arm.edit_bones.new(b.name); ebs[h] = eb
        m = Y_UP @ world[h]
        kids = children.get(h, [])
        length = 0.05
        if kids:
            d = [(world[k].translation - world[h].translation).length for k in kids]
            length = max(0.01, max(d))
        eb.head = (0, 0, 0); eb.tail = (0, length, 0)
        eb.matrix = m
    for h, b in skel.bones.items():
        if b.parent is not None and b.parent in ebs:
            ebs[h].parent = ebs[b.parent]
    bpy.ops.object.mode_set(mode='OBJECT')
    view.objects.active = prev
    for pb in ob.pose.bones:
        pb.rotation_mode = 'QUATERNION'
    ob.show_in_front = False
    arm.display_type = 'STICK'
    return ob


def _native_people():
    """The people module in C++ (built into BlenderViz)."""
    import _viz_people
    return _viz_people


def apply_clip(arm_ob, skel_clip, name=None, bind=None):
    """Turn the clip's animation into an action on arm_ob (bones matched by name)."""
    anim = skel_clip.animations[0]
    by_name = {b.name: b for b in (bind or skel_clip).bones.values()}
    clip_names = {h: b.name for h, b in skel_clip.bones.items()}
    act = bpy.data.actions.new(name or anim.name)
    if arm_ob.animation_data is None:
        arm_ob.animation_data_create()
    arm_ob.animation_data.action = act
    for h, keys in anim.tracks.items():
        bname = clip_names.get(h)
        if bname not in arm_ob.pose.bones or not keys:
            continue
        b = by_name.get(bname) or skel_clip.bones[h]
        (rq0, rq1, rq2, rq3), (l0, l1, l2) = _native_people().clip_channels(keys, tuple(b.rot), FPS_CLIP)
        base = 'pose.bones["%s"].' % bname
        linear = [1] * len(keys)
        for path, chans in (("rotation_quaternion", (rq0, rq1, rq2, rq3)), ("location", (l0, l1, l2))):
            for c, data in enumerate(chans):
                fc = act.fcurve_ensure_for_datablock(arm_ob, base + path, index=c, group_name=bname)
                fc.keyframe_points.add(len(keys))
                fc.keyframe_points.foreach_set("co", array.array('f', data))
                fc.keyframe_points.foreach_set("interpolation", linear)  # LINEAR
                fc.update()
    act["clip_length"] = anim.length
    act.use_frame_range = True
    act.frame_range = (1.0, 1.0 + anim.length * FPS_CLIP)
    return act


# ---------------------------------------------------------------- import

def import_y(path, texture_size="2048", collection=None, variant=0):
    y = anima_y.YFile(path)
    m = y.mesh()
    if m is None:
        raise ValueError("%s has no person in it (it may be a motion clip)" % os.path.basename(path))
    name = os.path.splitext(os.path.basename(path))[0]
    folder = _cache_dir(name)
    collection = collection or bpy.context.collection
    me, pos = _build_mesh(name, m)
    sets, variants = _texture_sets(y, texture_size)
    for s in m.submeshes:
        me.materials.append(_material(y, s.material, sets, variants, folder, variant, owner=name))
    ob = bpy.data.objects.new(name, me); collection.objects.link(ob)
    ob["people_source"] = path
    ob["people_kind"] = "anima"
    ob["people_description"] = y.description
    skel = y.skeleton()
    arm = None
    if skel and (m.shared_weights or any(s.weights for s in m.submeshes)):
        arm = _build_armature(name + "_rig", skel, collection)
        remap = _weld_map(me, pos)
        groups = {}
        for v, h, w in m.shared_weights:
            b = skel.bones.get(h)
            if b is None or remap[v] is None:
                continue
            g = groups.get(h) or ob.vertex_groups.new(name=b.name); groups[h] = g
            g.add([remap[v]], w, 'REPLACE')
        ob.parent = arm
        mod = ob.modifiers.new("Armature", 'ARMATURE'); mod.object = arm
        arm["people_source"] = path
    if variants:
        ob["people_variants"] = len(variants)
    return ob, arm, skel


def import_clip(path, arm_ob, bind_skel=None):
    y = anima_y.YFile(path)
    k = y.skeleton()
    if not k or not k.animations:
        raise ValueError("%s has no motion in it" % os.path.basename(path))
    return apply_clip(arm_ob, k, os.path.splitext(os.path.basename(path))[0], bind_skel)


# ---------------------------------------------------------------- baked cycles and crowds
#
# A crowd person is a motion baked into one mesh per frame (shared by every instance), so a
# thousand walkers cost no more than a thousand scatter items. Each mesh carries a "velocity"
# attribute so render engines can blur the limbs.

class Body:
    """A person made of several meshes (skin, clothes, hair), baked as one mesh per frame.

    The meshes are joined once; every later frame is a copy with other positions, so all frames share
    their faces and UVs. Hair strands are thinned: walkers are seen from some way off, and strands
    are most of a person's faces."""
    STRAND_KEEP = 3          # one strand in three is kept

    def __init__(self, obs):
        self.obs = list(obs)
        self.base = None
        self.parts = []      # (object, which of its points are kept or None), in the joined order

    @staticmethod
    def _strands(me):
        """The points to keep of a mesh of many small loose strips, or None when it is not one."""
        nv, nl = len(me.vertices), len(me.loops)
        if len(me.polygons) < 8000:
            return None
        cv = np.empty(nl, np.int32); me.loops.foreach_get("vertex_index", cv)
        st = np.empty(len(me.polygons), np.int32); me.polygons.foreach_get("loop_start", st)
        lo, hi = np.minimum.reduceat(cv, st), np.maximum.reduceat(cv, st)
        # a strip ends at a point that no face reaches across
        span = np.zeros(nv + 1, np.int32)
        np.add.at(span, lo, 1); np.add.at(span, hi, -1)
        strip = np.concatenate(([0], np.cumsum(np.cumsum(span)[:nv - 1] == 0)))
        if strip[-1] + 1 < 300:
            return None
        return strip % Body.STRAND_KEEP == 0

    def _join(self, dg):
        """One mesh of all parts as they are now. Points know their part, so the order is certain."""
        sc = bpy.context.scene
        tmp, keeps = [], []
        for k, o in enumerate(self.obs):
            me = bpy.data.meshes.new_from_object(o.evaluated_get(dg), preserve_all_data_layers=True, depsgraph=dg)
            me.transform(o.matrix_world)
            keep = self._strands(me)
            if keep is not None:
                bm = bmesh.new(); bm.from_mesh(me); bm.verts.ensure_lookup_table()
                bmesh.ops.delete(bm, geom=[bm.verts[i] for i in np.flatnonzero(~keep)], context='VERTS')
                bm.to_mesh(me); bm.free()
            a = me.attributes.new("_part", 'INT', 'POINT')
            a.data.foreach_set("value", np.full(len(me.vertices), k, np.int32))
            t = bpy.data.objects.new("_body_part", me); sc.collection.objects.link(t)
            tmp.append(t); keeps.append(keep)
        used = [t.data for t in tmp]
        with bpy.context.temp_override(active_object=tmp[0], object=tmp[0], selected_objects=tmp,
                                       selected_editable_objects=tmp):
            bpy.ops.object.join()
        me = tmp[0].data
        for m in used:                      # joining leaves the meshes of the parts behind
            if m != me and m.users == 0:
                bpy.data.meshes.remove(m)
        part = np.empty(len(me.vertices), np.int32); me.attributes["_part"].data.foreach_get("value", part)
        me.attributes.remove(me.attributes["_part"])
        order = part[np.concatenate(([True], part[1:] != part[:-1]))]
        if len(order) != len(set(order.tolist())):
            raise ValueError("the parts of the person got mixed")
        self.parts = [(self.obs[k], keeps[k]) for k in order]
        bpy.data.objects.remove(tmp[0])
        self.base = me

    def frame(self, dg):
        """The whole person at the current frame: (mesh, points), world space."""
        if self.base is None:
            self._join(dg)
        co = []
        for o, keep in self.parts:
            e = o.evaluated_get(dg)
            me = e.data
            p = np.empty(len(me.vertices) * 3, np.float32); me.vertices.foreach_get("co", p)
            p = p.reshape(-1, 3)
            if keep is not None:
                p = p[keep]
            m = np.array(o.matrix_world, np.float32)
            co.append(p @ m[:3, :3].T + m[:3, 3])
        co = np.concatenate(co)
        me = self.base.copy()
        me.vertices.foreach_set("co", co.ravel()); me.update()
        return me, co

    def free(self):
        if self.base is not None:
            bpy.data.meshes.remove(self.base); self.base = None


def _world_points(mesh_ob, dg):
    if isinstance(mesh_ob, Body):
        return mesh_ob.frame(dg)
    me = bpy.data.meshes.new_from_object(mesh_ob.evaluated_get(dg), depsgraph=dg)
    me.transform(mesh_ob.matrix_world)
    p = np.empty(len(me.vertices) * 3, np.float32); me.vertices.foreach_get("co", p)
    return me, p.reshape(-1, 3)


def _bone(arm, *keys, avoid=("end", "toe", "twist")):
    for pb in arm.pose.bones:
        n = pb.name.lower()
        if all(k in n for k in keys) and not any(a in n for a in avoid):
            return pb
    return None


def measure_cycle(arm, action, fps):
    """(frames in the loop, walking speed m/s, forward direction, per-frame drift vector)."""
    sc = bpy.context.scene
    s, e = action.frame_range
    s, e = int(round(s)), int(round(e))
    hips = _bone(arm, "hip") or arm.pose.bones[0]

    def at(pb, f):
        sc.frame_set(f); return arm.matrix_world @ pb.head
    h0, he = at(hips, s), at(hips, e)
    drift = Vector((he.x - h0.x, he.y - h0.y, 0))
    n = e - s
    if drift.length > 0.3:
        return n, drift.length / (n / fps), drift.normalized(), drift / n
    # in place: the planted foot slides backwards at walking speed
    feet = [pb for pb in arm.pose.bones if "foot" in pb.name.lower() and not any(a in pb.name.lower() for a in ("end", "toe"))]
    track = {pb.name: [at(pb, f) for f in range(s, e + 1)] for pb in feet}
    vels = []
    for pts in track.values():
        zmin = min(p.z for p in pts)
        for a, b in zip(pts, pts[1:]):
            if a.z < zmin + 0.02 and b.z < zmin + 0.02:
                vels.append(Vector((b.x - a.x, b.y - a.y, 0)) * fps)
    if not vels:
        return n, 0.0, Vector((0, -1, 0)), Vector()
    mean = sum(vels, Vector()) / len(vels)
    speed = float(np.median([v.length for v in vels]))
    fwd = -mean.normalized() if speed > 0.05 else Vector((0, -1, 0))
    return n, (speed if speed > 0.05 else 0.0), fwd, Vector()


def _contacts(arm):
    """Points that touch the ground: for each foot, its ankle and its ball (head and tail of the bone)."""
    feet = [pb for pb in arm.pose.bones if "foot" in pb.name.lower()
            and not any(a in pb.name.lower() for a in ("end", "toe", "twist", "ik", "target"))]
    if not feet:
        feet = [pb for pb in arm.pose.bones if any(k in pb.name.lower() for k in ("ankle", "calf", "shin"))]
    return feet


def foot_progress(arm, s, n, fwd, root):
    """How far the body really moves at each frame of the loop, read from the foot on the ground.

    root(i) is the offset taken out of frame i when it is baked. The walker is then moved by
    progress[i] instead of at a steady speed, so the planted foot stays where it is: the
    foot-locking that keeps feet from sliding. Returns n + 1 values (the last one is the stride)."""
    sc = bpy.context.scene
    feet = _contacts(arm)
    if not feet:
        return None
    mw = arm.matrix_world
    pts = []
    for i in range(n + 1):
        sc.frame_set(s + i)
        r = root(i)
        pts.append([((mw @ pb.head) - r, (mw @ pb.tail) - r) for pb in feet])
    prog = [0.0]
    for i in range(n):
        # the lowest contact point now, followed to the next frame
        f, k = min(((f, k) for f in range(len(feet)) for k in (0, 1)), key=lambda fk: pts[i][fk[0]][fk[1]].z)
        dv = pts[i + 1][f][k] - pts[i][f][k]
        prog.append(prog[-1] + max(0.0, -(dv.x * fwd.x + dv.y * fwd.y)))
    return prog


def progress_object(col, prog, parent):
    """A small point cloud holding the progress table (x of point i = progress at frame i) for the nodes."""
    name = col.name + " progress"
    me = bpy.data.meshes.new(name)
    me.vertices.add(len(prog))
    me.vertices.foreach_set("co", [c for v in prog for c in (v, 0.0, 0.0)])
    me.update()
    ob = bpy.data.objects.new(name, me)
    parent.objects.link(ob)
    col["people_progress"] = ob.name
    col["people_stride"] = prog[-1]
    return ob


def bake_cycle(mesh_ob, arm, action, name, frames_parent=None):
    """Bake one motion loop of a rigged person into a hidden collection of frame meshes.

    The person walks along +Y at the origin. Returns (collection, frames, speed in m/s)."""
    sc = bpy.context.scene
    fps = sc.render.fps / sc.render.fps_base
    arm.animation_data.action = action
    n, speed, fwd, step = measure_cycle(arm, action, fps)
    s = int(round(action.frame_range[0]))
    dg = bpy.context.evaluated_depsgraph_get()
    sc.frame_set(s)
    hips = _bone(arm, "hip") or arm.pose.bones[0]
    c = arm.matrix_world @ hips.head
    align = Matrix.Rotation(math.atan2(fwd.x, fwd.y), 4, 'Z') @ Matrix.Translation(Vector((-c.x, -c.y, 0)))
    col = bpy.data.collections.new(name)
    (frames_parent or sc.collection).children.link(col)
    to_local = Matrix.Rotation(math.atan2(fwd.x, fwd.y), 3, 'Z')
    prog = None
    try:
        prog = foot_progress(arm, s, n, fwd, lambda i: step * i)
    except Exception as ex:
        print("people: no foot progress for", name, ex)
    pts, meshes = [], []
    for i in range(n):
        sc.frame_set(s + i)
        me, _ = _world_points(mesh_ob, dg)
        me.transform(align @ Matrix.Translation(-step * i))
        me.name = "%s_%03d" % (name, i)
        p = np.empty(len(me.vertices) * 3, np.float32); me.vertices.foreach_get("co", p)
        pts.append(p.reshape(-1, 3)); meshes.append(me)
    # progress from the shoe soles themselves: whatever touches the ground in two frames running
    # should not move, so the walker moves forward by as much as those points go back
    mesh_prog, used = [0.0], 0
    for i in range(n):
        a, b = pts[i], pts[(i + 1) % n]
        ground = min(float(a[:, 2].min()), float(b[:, 2].min()))
        low = (a[:, 2] < ground + 0.02) & (b[:, 2] < ground + 0.02)
        if low.sum() >= 3:
            inc = max(0.0, -float(np.median(b[low, 1] - a[low, 1])))
            used += 1
        elif prog:
            inc = prog[i + 1] - prog[i]       # nothing on the ground in both frames: use the foot bones
        else:
            mesh_prog = None
            break
        mesh_prog.append(mesh_prog[-1] + inc)
    if mesh_prog and mesh_prog[-1] > 0.2:
        prog = mesh_prog
    for i, me in enumerate(meshes):
        vel = (pts[(i + 1) % n] - pts[i]) * fps
        a = me.attributes.new("velocity", 'FLOAT_VECTOR', 'POINT'); a.data.foreach_set("vector", vel.ravel())
        col.objects.link(bpy.data.objects.new(me.name, me))
    col["people_frames"] = n
    if prog and prog[-1] > 0.2:
        speed = prog[-1] * fps / n          # the speed the feet really give
        progress_object(col, prog, frames_parent or sc.collection)
    col["people_speed"] = speed
    return col, n, speed


def instance_by_type(nd, ln, points, types, kind, frame_index, rotation, selection=None):
    """Instances for points from several walkers: each walker's frames come from its own
    collection, picked by the point's walker number. (One combined collection would depend on
    the order Blender sorts its objects in, and people would swap bodies mid-walk.)"""
    joins = []
    for i, col in enumerate(types):
        if col is None:
            continue
        ci = nd.new('GeometryNodeCollectionInfo'); ci.inputs['Collection'].default_value = col
        ci.inputs['Separate Children'].default_value = True; ci.inputs['Reset Children'].default_value = True
        cmp = nd.new('FunctionNodeCompare'); cmp.data_type = 'FLOAT'; cmp.operation = 'EQUAL'
        cmp.inputs['Epsilon'].default_value = 0.1
        ln.new(kind, cmp.inputs['A']); cmp.inputs['B'].default_value = float(i)
        iop = nd.new('GeometryNodeInstanceOnPoints')
        ln.new(points, iop.inputs['Points'])
        if selection is None:
            ln.new(cmp.outputs['Result'], iop.inputs['Selection'])
        else:
            gt = nd.new('FunctionNodeCompare'); gt.data_type = 'FLOAT'; gt.operation = 'GREATER_THAN'
            ln.new(selection, gt.inputs['A']); gt.inputs['B'].default_value = 0.5
            both = nd.new('FunctionNodeBooleanMath'); both.operation = 'AND'
            ln.new(cmp.outputs['Result'], both.inputs[0]); ln.new(gt.outputs['Result'], both.inputs[1])
            ln.new(both.outputs[0], iop.inputs['Selection'])
        ln.new(ci.outputs[0], iop.inputs['Instance'])
        iop.inputs['Pick Instance'].default_value = True
        ln.new(frame_index, iop.inputs['Instance Index'])
        ln.new(rotation, iop.inputs['Rotation'])
        joins.append(iop.outputs[0])
    join = nd.new('GeometryNodeJoinGeometry')
    for j in reversed(joins):
        ln.new(j, join.inputs[0])
    return join.outputs[0]


def bake_actor(mesh_ob, arm, action, name, frames=120, step=2, frames_parent=None, facing=None):
    """Bake a person doing something in place (standing, talking, sitting): up to `frames` meshes,
    one every `step` scene frames from the start of the action, facing +Y, centred on the hips.
    Played back and forth (ping-pong) by areas, so clips that do not loop show no jump."""
    sc = bpy.context.scene
    fps = sc.render.fps / sc.render.fps_base
    arm.animation_data.action = action
    s, e = int(round(action.frame_range[0])), int(round(action.frame_range[1]))
    n = max(2, min(frames, (e - s) // step + 1))
    hips = _bone(arm, "hip") or arm.pose.bones[0]
    sc.frame_set(s)
    c = arm.matrix_world @ hips.head
    fwd = facing if facing is not None else Vector((0, -1, 0))
    align = Matrix.Rotation(math.atan2(fwd.x, fwd.y), 4, 'Z') @ Matrix.Translation(Vector((-c.x, -c.y, 0)))
    dg = bpy.context.evaluated_depsgraph_get()
    col = bpy.data.collections.new(name)
    (frames_parent or sc.collection).children.link(col)
    pts, meshes, hip_z = [], [], []
    for i in range(n):
        sc.frame_set(s + i * step)
        hip_z.append((arm.matrix_world @ hips.head).z)
        me, _ = _world_points(mesh_ob, dg)
        me.transform(align)
        me.name = "%s_%03d" % (name, i)
        p = np.empty(len(me.vertices) * 3, np.float32); me.vertices.foreach_get("co", p)
        pts.append(p.reshape(-1, 3)); meshes.append(me)
    for i, me in enumerate(meshes):
        j = i + 1 if i + 1 < n else i - 1           # ping-pong: the neighbour in playing order
        vel = (pts[j] - pts[i]) * (fps / step) * (1 if i + 1 < n else -1)
        a = me.attributes.new("velocity", 'FLOAT_VECTOR', 'POINT'); a.data.foreach_set("vector", vel.ravel())
        col.objects.link(bpy.data.objects.new(me.name, me))
    col["people_frames"] = n
    col["people_step"] = step
    col["people_speed"] = 0.0
    col["people_hip_z"] = float(sum(hip_z) / len(hip_z))
    return col


def _crowd_nodes(types, length):
    ng = bpy.data.node_groups.new("People Crowd", 'GeometryNodeTree')
    ng.interface.new_socket("Geometry", in_out='INPUT', socket_type='NodeSocketGeometry')
    ng.interface.new_socket("Geometry", in_out='OUTPUT', socket_type='NodeSocketGeometry')
    nd, ln = ng.nodes, ng.links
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
    rate, off, dr, nfr, kind, spd = (attr(k) for k in ("rate", "offset", "dir", "frames", "kind", "speed_f"))
    vl = nd.new('ShaderNodeValue'); vl.outputs[0].default_value = length; vl.label = "Length"
    length = vl.outputs[0]
    idx = op('FLOORED_MODULO', op('FLOOR', op('ADD', op('MULTIPLY', frame, rate), off)), nfr)
    dist = op('MULTIPLY', op('MULTIPLY', dr, op('MULTIPLY', rate, spd)), frame)
    sep = nd.new('ShaderNodeSeparateXYZ'); ln.new(nd.new('GeometryNodeInputPosition').outputs[0], sep.inputs[0])
    half = op('MULTIPLY', length, 0.5)
    ny = op('SUBTRACT', op('FLOORED_MODULO', op('ADD', op('ADD', sep.outputs['Y'], dist), half), length), half)
    comb = nd.new('ShaderNodeCombineXYZ'); ln.new(sep.outputs['X'], comb.inputs['X']); ln.new(ny, comb.inputs['Y'])
    setp = nd.new('GeometryNodeSetPosition'); ln.new(gi.outputs[0], setp.inputs['Geometry']); ln.new(comb.outputs[0], setp.inputs['Position'])
    rc = nd.new('ShaderNodeCombineXYZ'); ln.new(op('MULTIPLY', op('SUBTRACT', 1.0, dr), math.pi / 2), rc.inputs['Z'])
    e2r = nd.new('FunctionNodeEulerToRotation'); ln.new(rc.outputs[0], e2r.inputs[0])
    ln.new(instance_by_type(nd, ln, setp.outputs[0], types, kind, idx, e2r.outputs[0]), go.inputs[0])
    return ng


def build_crowd(cycles, count=500, width=30.0, length=60.0, seed=1, name="Crowd"):
    """Walkers in two directions over a width x length area. cycles: [(collection, frames, speed)]."""
    import random
    rnd = random.Random(seed)
    sc = bpy.context.scene
    fps = sc.render.fps / sc.render.fps_base
    holder = bpy.data.collections.new(name + " Frames"); sc.collection.children.link(holder)
    for col, n, _ in cycles:
        if col.name in sc.collection.children:
            sc.collection.children.unlink(col)
        holder.children.link(col)
    holder.hide_render = True
    lc = bpy.context.view_layer.layer_collection.children.get(holder.name)
    if lc:
        lc.exclude = True
    pm = bpy.data.meshes.new(name)
    pm.from_pydata([(rnd.uniform(-width / 2, width / 2), rnd.uniform(-length / 2, length / 2), 0) for _ in range(count)], [], [])
    pick = [rnd.randrange(len(cycles)) for _ in range(count)]
    cols = {"offset": [rnd.uniform(0, cycles[p][1]) for p in pick],
            "rate": [rnd.uniform(0.88, 1.12) for _ in pick],
            "dir": [1.0 if rnd.random() < 0.5 else -1.0 for _ in pick],
            "frames": [float(cycles[p][1]) for p in pick],
            "kind": [float(p) for p in pick],
            "speed_f": [cycles[p][2] / fps for p in pick]}
    for k, v in cols.items():
        a = pm.attributes.new(k, 'FLOAT', 'POINT'); a.data.foreach_set("value", v)
    pm.attributes.new("id", 'INT', 'POINT').data.foreach_set("value", list(range(count)))
    ob = bpy.data.objects.new(name, pm); sc.collection.objects.link(ob)
    mod = ob.modifiers.new("People", 'NODES'); mod.node_group = _crowd_nodes([c for c, _, _ in cycles], length)
    return ob


# ---------------------------------------------------------------- operators

class PEOPLE_OT_import_y(bpy.types.Operator):
    """Import a person from an Anima .y file, with textures and, for rigged people, the skeleton"""
    bl_idname = "people.import_y"
    bl_label = "Import Anima Person (.y)"
    bl_options = {'REGISTER', 'UNDO'}

    filepath: StringProperty(subtype='FILE_PATH')
    filter_glob: StringProperty(default="*.y", options={'HIDDEN'})
    texture_size: EnumProperty(name="Textures", items=(("render", "Full", ""), ("2048", "2K", ""),
                                                      ("1024", "1K", ""), ("512", "512", "")), default="2048")

    def execute(self, context):
        try:
            ob, arm, _ = import_y(self.filepath, self.texture_size)
        except Exception as ex:
            self.report({'ERROR'}, str(ex)); return {'CANCELLED'}
        for o in context.selected_objects:
            o.select_set(False)
        top = arm or ob
        top.location = context.scene.cursor.location
        top.select_set(True); context.view_layer.objects.active = top
        return {'FINISHED'}

    def invoke(self, context, event):
        context.window_manager.fileselect_add(self); return {'RUNNING_MODAL'}


class PEOPLE_OT_apply_clip(bpy.types.Operator):
    """Apply an Anima motion clip (.y) to the active rigged person"""
    bl_idname = "people.apply_clip"
    bl_label = "Apply Motion Clip (.y)"
    bl_options = {'REGISTER', 'UNDO'}

    filepath: StringProperty(subtype='FILE_PATH')
    filter_glob: StringProperty(default="*.y", options={'HIDDEN'})

    @classmethod
    def poll(cls, context):
        ob = context.active_object
        return ob and (ob.type == 'ARMATURE' or (ob.parent and ob.parent.type == 'ARMATURE'))

    def execute(self, context):
        ob = context.active_object
        arm = ob if ob.type == 'ARMATURE' else ob.parent
        try:
            act = import_clip(self.filepath, arm)
        except Exception as ex:
            self.report({'ERROR'}, str(ex)); return {'CANCELLED'}
        sc = context.scene
        sc.frame_end = max(sc.frame_end, int(act.frame_range[1]))
        return {'FINISHED'}

    def invoke(self, context, event):
        context.window_manager.fileselect_add(self); return {'RUNNING_MODAL'}


def _menu_import(self, context):
    self.layout.operator(PEOPLE_OT_import_y.bl_idname, text="Anima Person (.y)")


classes = (PEOPLE_OT_import_y, PEOPLE_OT_apply_clip)


def register():
    for c in classes:
        bpy.utils.register_class(c)
    bpy.types.TOPBAR_MT_file_import.append(_menu_import)


def unregister():
    bpy.types.TOPBAR_MT_file_import.remove(_menu_import)
    for c in reversed(classes):
        bpy.utils.unregister_class(c)
