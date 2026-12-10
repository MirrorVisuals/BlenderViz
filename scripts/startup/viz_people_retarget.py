"""BlenderViz people: put any motion on any rigged person.

Bones are recognised by name (Anima, Mixamo, Render People, Rigify, MPFB, Character Creator and
similar), so motions from one library play on people from another. Each mapped bone takes the
source bone's movement away from its rest pose, after the two rest poses have been lined up
(an A-pose rig can play a T-pose clip). The hips' travel is scaled by leg length, so feet keep
their footing on a taller or shorter person.
"""
import math
import os
import re

import bpy
from mathutils import Matrix, Quaternion, Vector

_SKIP = ("twist", "end", "nub", "roll", "ik", "pole", "target", "jaw", "eye", "mouth", "lid", "brow", "tongue",
         "teeth", "breast", "hair", "skirt", "bag", "prop", "helper", "_tip", "mch", "org", "def_")
_FINGERS = ("thumb", "index", "middle", "ring", "pinky")


def _side(n):
    if "left" in n or re.search(r"(^|[_\.\s:\-])l($|[_\.\s\-\d])", n):
        return "L"
    if "right" in n or re.search(r"(^|[_\.\s:\-])r($|[_\.\s\-\d])", n):
        return "R"
    return ""


def canon(name):
    """('hand', 'L'), ('spine', ''), ('index2', 'R') ... or None for bones not used."""
    n = name.lower()
    if ":" in n:
        n = n.split(":")[-1]
    if any(s in n for s in _SKIP) or n.endswith(("_end", "end", "nub")):
        return None
    side = _side(n)
    core = re.sub(r"left|right", "", n)
    for f in _FINGERS:
        if f in core:
            m = re.search(r"(\d+)", core.split(f, 1)[1])
            idx = int(m.group(1)) if m else 1
            return (f + str(min(idx, 3) if idx > 0 else 1), side) if side else None
    if side:
        for part, keys in (("forearm", ("forearm", "lowerarm", "elbow", "arm_lower")),
                           ("shoulder", ("shoulder", "clavicle", "collar")),
                           ("upperarm", ("upperarm", "uparm", "arm_upper", "arm")),
                           ("hand", ("hand", "wrist")),
                           ("thigh", ("upleg", "thigh", "upperleg", "leg_upper")),
                           ("toe", ("toe", "ball")),
                           ("foot", ("foot", "ankle")),
                           ("shin", ("calf", "shin", "lowerleg", "knee", "leg_lower", "leg"))):
            if any(k in core for k in keys):
                return (part, side)
        return None
    for part, keys in (("hips", ("hips", "hip", "pelvis")), ("head", ("head",)), ("neck", ("neck",)),
                       ("spine", ("spine", "chest", "torso", "abdomen", "waist")), ("root", ("root",))):
        if any(k in core for k in keys):
            return (part, "")
    return None


def _depth(b):
    d = 0
    while b.parent:
        d += 1; b = b.parent
    return d


def _prefix(arm):
    """A prefix every bone shares (rp_eric_rigged_001_hand_l), so it cannot be mistaken for a part."""
    import os
    names = [b.name for b in arm.data.bones]
    p = os.path.commonprefix(names) if len(names) > 3 else ""
    return p if len(p) > 3 else ""


def rig_map(arm):
    """{canonical key: bone name}; chains (spine, neck) are keyed ('spine', i/n position)."""
    singles, chains = {}, {"spine": [], "neck": []}
    cut = len(_prefix(arm))
    for b in sorted(arm.data.bones, key=lambda b: not b.use_deform):   # deform bones first
        c = canon(b.name[cut:])
        if c is None:
            continue
        if c[0] in chains:
            chains[c[0]].append(b)
        elif c not in singles:
            singles[c] = b.name
    out = dict(singles)
    for k, bones in chains.items():
        bones.sort(key=_depth)
        out[(k, "chain")] = [b.name for b in bones]
    return out


def _pairs(src, dst):
    """[(target bone, source bone)] for bones both rigs have; chains matched by position."""
    ms, md = rig_map(src), rig_map(dst)
    pairs = []
    for k, t in md.items():
        if k[1] == "chain":
            s = ms.get(k, [])
            if not s:
                continue
            for i, tb in enumerate(t):
                f = i / max(1, len(t) - 1) if len(t) > 1 else 1.0
                pairs.append((tb, s[min(len(s) - 1, round(f * (len(s) - 1)))]))
        elif k in ms and k[0] != "root":
            pairs.append((t, ms[k]))
    return pairs


def _rot(m):
    return m.to_3x3().normalized().to_quaternion()


def _facing(arm, rest=True):
    """Horizontal forward direction of the rig (world), from its hips or shoulders."""
    m = rig_map(arm)
    mw = arm.matrix_world
    for a, b in ((("thigh", "L"), ("thigh", "R")), (("upperarm", "L"), ("upperarm", "R")), (("shoulder", "L"), ("shoulder", "R"))):
        if a in m and b in m:
            if rest:
                pl, pr = mw @ arm.data.bones[m[a]].head_local, mw @ arm.data.bones[m[b]].head_local
            else:
                pl, pr = mw @ arm.pose.bones[m[a]].head, mw @ arm.pose.bones[m[b]].head
            f = Vector((0, 0, 1)).cross(pr - pl)
            f.z = 0
            if f.length > 1e-6:
                return f.normalized()
    return Vector((0, -1, 0))


_NEXT = {"shoulder": ("upperarm",), "upperarm": ("forearm",), "forearm": ("hand",),
         "hand": ("middle1", "index1", "ring1"), "thigh": ("shin",), "shin": ("foot",), "foot": ("toe",)}
for _f in _FINGERS:
    _NEXT[_f + "1"] = (_f + "2",); _NEXT[_f + "2"] = (_f + "3",)


def _joint_child(arm, bone):
    """The bone whose head is the next joint along this limb (the knee for a thigh, the ankle for a
    shin), looking through helper bones such as twist bones; None if there is none."""
    want = _NEXT.get((canon(bone.name[len(_prefix(arm)):]) or ("", ""))[0])
    if not want:
        return None
    cut = len(_prefix(arm))
    level = list(bone.children)
    for _ in range(3):
        for c in level:
            cc = canon(c.name[cut:])
            if cc and cc[0] in want:
                return c
        level = [g for c in level for g in c.children]
    return None


def _dir_rest(arm, bone):
    c = _joint_child(arm, bone)
    v = (c.head_local - bone.head_local) if c else (bone.tail_local - bone.head_local)
    return (arm.matrix_world.to_3x3() @ v).normalized()


def _dir_pose(arm, name):
    pb = arm.pose.bones[name]
    c = _joint_child(arm, pb.bone)
    v = (arm.pose.bones[c.name].head - pb.head) if c else (pb.tail - pb.head)
    return arm.matrix_world.to_3x3() @ v


def _leg_length(arm):
    m = rig_map(arm)
    mw = arm.matrix_world
    total, n = 0.0, 0
    for side in ("L", "R"):
        keys = [("thigh", side), ("shin", side), ("foot", side)]
        if all(k in m for k in keys):
            p = [mw @ arm.data.bones[m[k]].head_local for k in keys]
            total += (p[1] - p[0]).length + (p[2] - p[1]).length; n += 1
    return total / n if n else 0.0


def _frame(direction, ref):
    """Rotation whose Y axis is the direction and whose Z axis leans towards ref."""
    y = direction.normalized()
    z = ref - y * ref.dot(y)
    if z.length < 1e-4:
        alt = Vector((1, 0, 0)) if abs(y.x) < 0.9 else Vector((0, 1, 0))
        z = alt - y * alt.dot(y)
    z.normalize()
    x = y.cross(z)
    m = Matrix((x, y, z)).transposed()
    return m.to_quaternion()


# Feet keep the target's own rest angle (heels): see retarget().
FEET_OWN_REST = True


def _native():
    """The C++ module (`_viz_people`), unless BLENDERVIZ_PEOPLE_PYTHON is set (to compare)."""
    if os.environ.get("BLENDERVIZ_PEOPLE_PYTHON"):
        return None
    try:
        import _viz_people
    except ImportError:
        return None
    return _viz_people


def _flat(m):
    """A 4x4 matrix in Blender's memory order (column by column)."""
    return [x for col in m.col for x in col]


def _retarget_native(native, src, dst, frames, name, act_src, order, src_of, s_rest, t_rest, align,
                     yaw, yaw_inv, sw, tw_inv, tw_rot_inv, hips_t, rest_hips_s, rest_hips_t, scale):
    """The frame loop of retarget() with the bone math in C++: Blender evaluates the source at each
    frame, its pose matrices are read in one go, and the keys come back as ready buffers."""
    import array
    sc = bpy.context.scene
    src_index = {pb.name: i for i, pb in enumerate(src.pose.bones)}
    index = {b.name: i for i, b in enumerate(order)}
    bones = []
    for b in order:
        s = src_of.get(b.name)
        bones.append({"parent": index[b.parent.name] if b.parent is not None else -1,
                      "src": src_index[s] if s is not None else -1,
                      "hips": b.name == hips_t, "rest": _flat(b.matrix_local),
                      "s_rest_inv": tuple(s_rest[s].inverted()) if s is not None else (1.0, 0.0, 0.0, 0.0),
                      "align": tuple(align.get(b.name, Quaternion())), "t_rest": tuple(t_rest[b.name])})
    n_src = len(src.pose.bones)
    nums = list(range(frames[0], frames[1] + 1))
    poses = array.array('f', bytes(4 * 16 * n_src * len(nums)))
    buf = array.array('f', bytes(4 * 16 * n_src))
    for i, f in enumerate(nums):
        sc.frame_set(f)
        src.pose.bones.foreach_get("matrix", buf)
        poses[i * 16 * n_src:(i + 1) * 16 * n_src] = buf
    params = {"sw": _flat(sw), "sw_rot": tuple(_rot(sw)), "yaw": tuple(yaw), "yaw_inv": tuple(yaw_inv),
              "tw_inv": _flat(tw_inv), "tw_rot_inv": tuple(tw_rot_inv), "rest_hips_s": tuple(rest_hips_s),
              "rest_hips_t": tuple(rest_hips_t), "scale": float(scale), "n_src": n_src}
    keys = native.retarget_keys(bones, array.array('f', nums), poses, params)

    act = bpy.data.actions.new(name or ((act_src.name if act_src else "motion") + " > " + dst.name))
    if dst.animation_data is None:
        dst.animation_data_create()
    dst.animation_data.action = act
    n = len(nums)
    linear = [1] * n
    for b, (write, has_loc, rots, locs) in zip(order, keys):
        pb = dst.pose.bones[b.name]
        pb.rotation_mode = 'QUATERNION'
        if not write:
            continue
        base = 'pose.bones["%s"].' % b.name
        series = [("rotation_quaternion", rots)]
        if has_loc:
            series.append(("location", locs))
        for path, chans in series:
            for c, data in enumerate(chans):
                fc = act.fcurve_ensure_for_datablock(dst, base + path, index=c, group_name=b.name)
                fc.keyframe_points.add(n)
                fc.keyframe_points.foreach_set("co", memoryview(data).cast('f'))
                fc.keyframe_points.foreach_set("interpolation", linear)
                fc.update()
    return act


def retarget(src, dst, frames=None, name=None):
    """Bake the source armature's current motion onto dst as a new action. Returns the action."""
    sc = bpy.context.scene
    act_src = src.animation_data.action if src.animation_data else None
    if frames is None:
        frames = (int(act_src.frame_range[0]), int(act_src.frame_range[1])) if act_src else (sc.frame_start, sc.frame_end)
    pairs = _pairs(src, dst)
    if not pairs:
        raise ValueError("no matching bones between %s and %s" % (src.name, dst.name))
    src_of = {t: s for t, s in pairs}
    ms, md = rig_map(src), rig_map(dst)
    hips_s, hips_t = ms.get(("hips", "")), md.get(("hips", ""))

    # turn the motion from the source's facing to the target's
    fs, ft = _facing(src), _facing(dst)
    yaw = Quaternion((0, 0, 1), math.atan2(ft.y, ft.x) - math.atan2(fs.y, fs.x))
    yaw_inv = yaw.inverted()
    # rest poses, world space
    sw, tw = src.matrix_world, dst.matrix_world
    s_rest = {b.name: _rot(sw) @ _rot(b.matrix_local) for b in src.data.bones}
    t_rest = {b.name: _rot(tw) @ _rot(b.matrix_local) for b in dst.data.bones}
    # line the rest poses up (A-pose against T-pose), per mapped bone, with a full frame: the bone's
    # direction plus the body's forward direction (or up, for feet), so the twist is defined too
    fwd_t = _facing(dst)
    up = Vector((0, 0, 1))
    align = {}
    end_bones = []
    for t, s in pairs:
        dt = _dir_rest(dst, dst.data.bones[t])
        ds = yaw @ _dir_rest(src, src.data.bones[s])
        c = canon(dst.data.bones[t].name[len(_prefix(dst)):])
        if c is None or c[0] in ("hips", "spine", "neck", "head"):
            # the torso turns as the source body turns: which way a rig points these bones is
            # its own convention (a hip bone may point up or down), and their children hang off-axis
            align[t] = Quaternion()
            continue
        if c[0] in ("foot", "toe") and FEET_OWN_REST:
            # both rigs stand on their feet in their rest poses, so a foot keeps its own rest angle
            # and only takes the source's movement: a heeled shoe stays on its heel and its toe stays
            # down, instead of being turned to the slope of the source's (flat) foot
            align[t] = Quaternion()
            continue
        if _joint_child(dst, dst.data.bones[t]) is None or _joint_child(src, src.data.bones[s]) is None:
            # an end bone (toe, fingertip): no next joint to aim at, and a bone's own direction is
            # arbitrary in FBX files, so it is lined up like its parent and bends with it as in the source
            end_bones.append(t)
            continue
        ref = up if c[0] in ("foot", "toe") else fwd_t
        align[t] = _frame(ds, ref) @ _frame(dt, ref).inverted()
    for t in sorted(end_bones, key=lambda n: _depth(dst.data.bones[n])):
        p = dst.data.bones[t].parent
        while p is not None and p.name not in align:
            p = p.parent
        align[t] = align[p.name] if p is not None else Quaternion()
    # hips travel scaled by leg length (hip to knee to ankle), so the feet keep their footing
    scale = 1.0
    rest_hips_s = rest_hips_t = Vector()
    if hips_s and hips_t:
        rest_hips_s = sw @ src.data.bones[hips_s].head_local
        rest_hips_t = tw @ dst.data.bones[hips_t].head_local
        ls, lt = _leg_length(src), _leg_length(dst)
        if ls > 1e-4 and lt > 1e-4:
            scale = lt / ls
    order = sorted(dst.data.bones, key=_depth)
    tw_inv = tw.inverted()
    tw_rot_inv = _rot(tw).inverted()
    native = _native()
    if native is not None:
        act = _retarget_native(native, src, dst, frames, name, act_src, order, src_of, s_rest, t_rest, align,
                               yaw, yaw_inv, sw, tw_inv, tw_rot_inv, hips_t, rest_hips_s, rest_hips_t, scale)
        act.use_frame_range = True
        act.frame_range = frames
        act["retarget_source"] = src.name
        return act
    keys = {b.name: [] for b in order}
    for f in range(frames[0], frames[1] + 1):
        sc.frame_set(f)
        pose_arm = {}
        for b in order:
            parent = b.parent
            rest = b.matrix_local
            if parent is not None:
                local_rest = parent.matrix_local.inverted() @ rest
                chain = pose_arm[parent.name] @ local_rest
            else:
                chain = rest.copy()
            s = src_of.get(b.name)
            if s is not None:
                sw_pose = _rot(sw) @ _rot(src.pose.bones[s].matrix)
                delta = yaw @ (sw_pose @ s_rest[s].inverted()) @ yaw_inv
                world = delta @ align[b.name] @ t_rest[b.name]
                rot_arm = tw_rot_inv @ world
                head = chain.to_translation()
                if b.name == hips_t:
                    d = (sw @ src.pose.bones[s].head) - rest_hips_s
                    pos_w = rest_hips_t + (yaw @ d) * scale
                    head = tw_inv @ pos_w
                pose = Matrix.Translation(head) @ rot_arm.to_matrix().to_4x4()
            else:
                pose = chain
            pose_arm[b.name] = pose
            base = (parent.matrix_local.inverted() @ rest) if parent is not None else rest
            ref = (pose_arm[parent.name] @ base) if parent is not None else base
            basis = ref.inverted() @ pose
            keys[b.name].append((f, basis.to_quaternion(), basis.to_translation()))

    act = bpy.data.actions.new(name or ((act_src.name if act_src else "motion") + " > " + dst.name))
    if dst.animation_data is None:
        dst.animation_data_create()
    dst.animation_data.action = act
    for b in order:
        pb = dst.pose.bones[b.name]
        pb.rotation_mode = 'QUATERNION'
        ks = keys[b.name]
        if all(abs(q.w - 1) < 1e-6 and l.length < 1e-6 for _, q, l in ks):
            continue
        prev = None
        quats = []
        for _, q, _ in ks:
            q = q.copy()
            if prev is not None and q.dot(prev) < 0:
                q.negate()
            quats.append(q); prev = q
        base = 'pose.bones["%s"].' % b.name
        series = [("rotation_quaternion", 4, quats)]
        if b.name == hips_t or any(l.length > 1e-5 for _, _, l in ks):
            series.append(("location", 3, [l for _, _, l in ks]))
        for path, n, vals in series:
            for c in range(n):
                fc = act.fcurve_ensure_for_datablock(dst, base + path, index=c, group_name=b.name)
                fc.keyframe_points.add(len(ks))
                co = []
                for (f, _, _), v in zip(ks, vals):
                    co += (f, v[c])
                fc.keyframe_points.foreach_set("co", co)
                fc.keyframe_points.foreach_set("interpolation", [1] * len(ks))
                fc.update()
    act.use_frame_range = True
    act.frame_range = frames
    act["retarget_source"] = src.name
    return act


def direction_error(src, dst, frame):
    """Largest angle (degrees) between a mapped target bone and its source bone at a frame,
    after turning for facing; near 0 when the retarget is right."""
    bpy.context.scene.frame_set(frame)
    fs, ft = _facing(src), _facing(dst)
    yaw = Quaternion((0, 0, 1), math.atan2(ft.y, ft.x) - math.atan2(fs.y, fs.x))
    worst = 0.0
    for t, s in _pairs(src, dst):
        c = canon(t[len(_prefix(dst)):])
        if c is None or c[0] in ("hips", "spine", "neck", "head"):
            continue
        if FEET_OWN_REST and c[0] in ("foot", "toe"):
            continue        # feet keep their own rest angle, so they need not point as the source's do
        if _joint_child(dst, dst.data.bones[t]) is None or _joint_child(src, src.data.bones[s]) is None:
            continue
        dt = _dir_pose(dst, t)
        ds = yaw @ _dir_pose(src, s)
        if dt.length > 1e-6 and ds.length > 1e-6:
            worst = max(worst, math.degrees(dt.angle(ds)))
    return round(worst, 2)


def report(src, dst):
    """Which bones were matched (for checking a new rig)."""
    pairs = _pairs(src, dst)
    md = rig_map(dst)
    missing = [k for k in (("hips", ""), ("upperarm", "L"), ("upperarm", "R"), ("forearm", "L"), ("forearm", "R"),
                           ("hand", "L"), ("hand", "R"), ("thigh", "L"), ("thigh", "R"), ("shin", "L"), ("shin", "R"),
                           ("foot", "L"), ("foot", "R"), ("head", "")) if k not in md]
    return {"pairs": len(pairs), "missing": missing}


# ---------------------------------------------------------------- motions

ANIMA_CLIP_DIRS = (r"C:\Program Files\AXYZ design\anima\data\libraries\clips",)
_motions = {"list": [], "by_id": {}, "items": []}


def find_motions(rescan=False):
    """Every motion BlenderViz can put on a person: Anima clips (in the people folders and in an
    Anima installation), the motion of animated people, and FBX/BVH files in motion folders."""
    import glob
    import os
    import viz_people_library as L
    if _motions["list"] and not rescan:
        return _motions["list"]
    s = L.load_settings()
    out, seen = [], set()

    def add(mid, name, kind, path, group):
        if mid in seen:
            return
        seen.add(mid)
        out.append({"id": mid, "name": name, "kind": kind, "path": path, "group": group})
    people, clips, _ = L.scan(s.get("folders", [])) if s.get("folders") else ([], [], [])
    import anima_y
    for d in list(ANIMA_CLIP_DIRS) + s.get("motion_folders", []):
        for path in sorted(glob.glob(os.path.join(d, "**", "*.y"), recursive=True)):
            try:
                y = anima_y.YFile(path)
            except Exception:
                continue
            if y.kind == "Clip":
                clips.append({"path": path, "name": os.path.splitext(os.path.basename(path))[0]})
    for c in clips:
        add("clip:" + L._slug(c["path"]), c["name"], "anima", c["path"], "Anima")
    for e in people:
        if e["kind"] == "animated":
            add("person:" + e["id"], e["key"], "person", e["files"]["render"], e["source"])
    for d in s.get("motion_folders", []):
        for ext in ("fbx", "bvh"):
            for path in sorted(glob.glob(os.path.join(d, "**", "*." + ext), recursive=True)):
                add("file:" + L._slug(path), os.path.splitext(os.path.basename(path))[0], ext, path, os.path.basename(d))
    out.sort(key=lambda m: (m["group"], m["name"].lower()))
    _motions["list"] = out
    _motions["by_id"] = {m["id"]: m for m in out}
    _motions["items"] = []
    return out


def _motion_holder():
    col = bpy.data.collections.get("People Motions")
    if col is None:
        col = bpy.data.collections.new("People Motions")
    if col.name not in bpy.context.scene.collection.children:     # also in a scene made for baking
        bpy.context.scene.collection.children.link(col)
    for lc in bpy.context.view_layer.layer_collection.children:
        if lc.collection == col:
            lc.exclude = False
            lc.hide_viewport = True
    col.hide_render = True
    return col


def motion_source(motion):
    """An armature carrying the motion (made once per file, kept hidden in 'People Motions')."""
    import os
    for o in bpy.data.objects:
        if o.get("people_motion") == motion["id"] and o.type == 'ARMATURE':
            return o
    holder = _motion_holder()
    if motion["kind"] == "anima":
        import anima_y
        import viz_people
        k = anima_y.YFile(motion["path"]).skeleton()
        arm = viz_people._build_armature("Motion " + motion["name"], k, holder)
        viz_people.apply_clip(arm, k, motion["name"], k)
        objs = [arm]
    else:
        before = set(bpy.data.objects)
        if motion["kind"] == "bvh":
            bpy.ops.import_anim.bvh(filepath=motion["path"], update_scene_fps=False, update_scene_duration=False)
        else:
            bpy.ops.import_scene.fbx(filepath=motion["path"], use_anim=True)
        objs = [o for o in bpy.data.objects if o not in before]
        arm = next((o for o in objs if o.type == 'ARMATURE' and o.animation_data and o.animation_data.action), None)
        if arm is None:
            for o in objs:
                bpy.data.objects.remove(o)
            raise ValueError("%s has no armature motion" % os.path.basename(motion["path"]))
        meshes = [o for o in objs if o.type == 'MESH']
        objs = [o for o in objs if o.type != 'MESH']   # keep the armature and what it hangs from
        for o in meshes:
            bpy.data.objects.remove(o)
        for o in objs:
            for c in list(o.users_collection):
                c.objects.unlink(o)
            holder.objects.link(o)
    arm["people_motion"] = motion["id"]
    return arm


def person_armature(context, ob):
    """The armature of a rigged person: the object itself, its parent, or (for a placed person)
    the rig inside, after making the person real so it can move on its own."""
    if ob is None:
        return None
    if ob.type == 'ARMATURE':
        return ob
    if ob.parent and ob.parent.type == 'ARMATURE':
        return ob.parent
    if ob.instance_type == 'COLLECTION' and ob.instance_collection:
        col = ob.instance_collection
        if not any(o.type == 'ARMATURE' for o in col.all_objects):
            return None
        return make_person_real(context, ob)[1]
    return None


def make_person_real(context, inst):
    """Replace a placed person (a collection instance) by its own copy of the objects, rig included,
    so it can have its own motion. Returns (objects, armature)."""
    col = inst.instance_collection
    place = inst.matrix_world @ Matrix.Translation(-col.instance_offset)
    target = inst.users_collection[0] if inst.users_collection else context.collection
    copies = {}
    for o in col.all_objects:
        n = o.copy()
        if o.type == 'ARMATURE':
            n.data = o.data.copy()      # its own bones, so poses do not leak between people
        n.animation_data_clear()
        target.objects.link(n)
        copies[o] = n
    for o, n in copies.items():
        if o.parent in copies:
            n.parent = copies[o.parent]
        else:
            n.parent = None
            n.matrix_world = place @ o.matrix_world
        for m in n.modifiers:
            if getattr(m, "object", None) in copies:
                m.object = copies[m.object]
    arm = next((n for n in copies.values() if n.type == 'ARMATURE'), None)
    name = inst.name
    bpy.data.objects.remove(inst)
    for n in copies.values():
        n.select_set(False)
    root = next((n for n in copies.values() if n.parent is None), None)
    if root is not None:
        root.name = name
        root.select_set(True)
        context.view_layer.objects.active = root
    if arm is not None:
        arm.hide_viewport = False
        arm.hide_set(True)
    return list(copies.values()), arm


def action_fcurves(act):
    """All F-curves of an action (layered actions keep them in channel bags)."""
    if hasattr(act, "fcurves"):
        return list(act.fcurves)
    out = []
    for layer in act.layers:
        for strip in layer.strips:
            for bag in strip.channelbags:
                out += list(bag.fcurves)
    return out


def apply_motion(context, arm, motion, loop=True):
    src = motion_source(motion)
    act = retarget(src, arm, name="%s (%s)" % (motion["name"], arm.name))
    if loop:
        for fc in action_fcurves(act):
            if not any(m.type == 'CYCLES' for m in fc.modifiers):
                fc.modifiers.new('CYCLES')
    return act


def _motion_items(self, context):
    if not _motions["items"]:
        ms = find_motions()
        _motions["items"] = [(m["id"], m["name"], "%s motion from %s" % (m["kind"].upper() if m["kind"] in ("fbx", "bvh") else m["kind"].capitalize(), m["group"]))
                             for m in ms] or [("NONE", "No motions found", "Add Anima clips or a motion folder")]
    return _motions["items"]


class PEOPLE_OT_apply_motion(bpy.types.Operator):
    """Put the chosen motion on the selected rigged person (bones are matched by name, so motions
    from any library fit any rigged person)"""
    bl_idname = "people.apply_motion"
    bl_label = "Apply Motion"
    bl_options = {'REGISTER', 'UNDO'}

    loop: bpy.props.BoolProperty(name="Loop", default=True)

    @classmethod
    def poll(cls, context):
        ob = context.active_object
        return ob is not None and context.mode == 'OBJECT' and context.window_manager.people_motion != "NONE"

    def execute(self, context):
        import time
        m = _motions["by_id"].get(context.window_manager.people_motion)
        if m is None:
            find_motions(); m = _motions["by_id"].get(context.window_manager.people_motion)
        arm = person_armature(context, context.active_object)
        if arm is None:
            self.report({'WARNING'}, "Select a rigged person"); return {'CANCELLED'}
        t = time.time()
        try:
            act = apply_motion(context, arm, m, self.loop)
        except Exception as ex:
            self.report({'ERROR'}, str(ex)); return {'CANCELLED'}
        sc = context.scene
        end = int(act.frame_range[1])
        if sc.frame_end < end and not self.loop:
            sc.frame_end = end
        self.report({'INFO'}, "%s on %s (%.1f s)" % (m["name"], arm.name, time.time() - t))
        return {'FINISHED'}


class PEOPLE_OT_motions_refresh(bpy.types.Operator):
    """Look for motions again"""
    bl_idname = "people.motions_refresh"
    bl_label = "Refresh Motions"

    def execute(self, context):
        find_motions(rescan=True)
        return {'FINISHED'}


def draw_motion(layout, context):
    box = layout.box()
    box.label(text="Motion", icon='ARMATURE_DATA')
    row = box.row(align=True)
    row.prop(context.window_manager, "people_motion", text="")
    row.operator(PEOPLE_OT_motions_refresh.bl_idname, text="", icon='FILE_REFRESH')
    box.operator(PEOPLE_OT_apply_motion.bl_idname, icon='PLAY')


_classes = (PEOPLE_OT_apply_motion, PEOPLE_OT_motions_refresh)


def register():
    bpy.types.WindowManager.people_motion = bpy.props.EnumProperty(name="Motion", items=_motion_items)
    for c in _classes:
        bpy.utils.register_class(c)


def unregister():
    for c in reversed(_classes):
        bpy.utils.unregister_class(c)
    del bpy.types.WindowManager.people_motion
