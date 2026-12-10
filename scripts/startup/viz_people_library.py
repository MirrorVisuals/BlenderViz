"""BlenderViz people: "My People", a local asset library built from people folders on this computer.

The person files stay where they are; the library holds one small .blend per person that links to
them, with a rendered preview, so people appear in the Asset Browser and in the scatter. Nothing
here is shipped: each user's library is built from the folders they own.
"""
import json
import math
import os
import re
import subprocess
import sys
import time
import uuid

import bpy
from bpy.props import StringProperty, IntProperty
from mathutils import Vector, Matrix

LIBRARY_NAME = "My People"
PEOPLE_EXT = (".y", ".obj", ".fbx", "_bvz.blend")   # *_bvz.blend: a ready person saved by BlenderViz (the free set)
MAX_EXT = ".max"
_SKIP_DIRS = ("max 20", "texture maps", "\\tex", "/tex", "thumbs", "__macosx")


# ---------------------------------------------------------------- settings

def _settings_path():
    return os.path.join(bpy.utils.user_resource('CONFIG', create=True), "blenderviz_people.json")


def load_settings():
    try:
        with open(_settings_path(), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"folders": []}


def save_settings(data):
    with open(_settings_path(), "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1)


def library_dir():
    return bpy.utils.user_resource('DATAFILES', path=os.path.join("blenderviz_people", LIBRARY_NAME), create=True)


# ---------------------------------------------------------------- texture size

TEXTURE_SIZES = (("1024", "1K", "Textures at most 1024 pixels: light, for crowds seen from afar"),
                 ("2048", "2K", "Textures at most 2048 pixels: sharp enough for most shots"),
                 ("4096", "4K", "Textures at most 4096 pixels: for people close to the camera"),
                 ("FULL", "Full", "The textures as the library has them (often 8K: heavy)"))
_IMG_SAVE = {".png": 'PNG', ".tga": 'PNG', ".tif": 'PNG', ".tiff": 'PNG', ".bmp": 'PNG'}
_small = set()   # originals already within a size, so they are not loaded again


def texture_size():
    v = load_settings().get("texture_size", "2048")
    return v if v in {k for k, _, _ in TEXTURE_SIZES} else "2048"


def set_texture_size(v):
    s = load_settings(); s["texture_size"] = v; save_settings(s)


def _sized_plan(path, px):
    """(key, copy path, format) of the sized copy of an image, or None when it is used as it is."""
    path = os.path.normpath(path)
    try:
        st = os.stat(path)
    except OSError:
        return None
    stem, ext = os.path.splitext(os.path.basename(path))
    ext = ext.lower()
    if ext in (".exr", ".hdr"):
        return None
    import hashlib
    tag = hashlib.md5(("%s|%d|%d" % (os.path.normcase(path), int(st.st_mtime), st.st_size)).encode()).hexdigest()[:8]
    key = (os.path.normcase(path), px)
    if key in _small:
        return None
    d = bpy.utils.user_resource('DATAFILES', path=os.path.join("blenderviz_people", "textures", str(px)), create=True)
    fmt = _IMG_SAVE.get(ext, 'JPEG')
    return key, os.path.join(d, "%s_%s%s" % (stem, tag, ".png" if fmt == 'PNG' else ".jpg")), fmt


def _resize_parallel(paths, px):
    """Make the missing sized copies of many images at once (in C++, in parallel)."""
    try:
        import _viz_people
    except ImportError:
        return
    if not hasattr(_viz_people, "resize_images") or os.environ.get("BLENDERVIZ_PEOPLE_PYTHON"):
        return
    jobs, keys = [], []
    for p in dict.fromkeys(os.path.normpath(p) for p in paths):
        plan = _sized_plan(p, px)
        if plan is None or os.path.exists(plan[1]):
            continue
        key, out, fmt = plan
        jobs.append((p, out, px, fmt == 'PNG'))
        keys.append(key)
    if not jobs:
        return
    for key, status in zip(keys, _viz_people.resize_images(jobs)):
        if status == 1:
            _small.add(key)                     # already small: used as it is


def sized_texture(path, px):
    """A copy of the image no larger than px pixels on its long side, made once and kept in
    the library's texture cache. Returns the original path when it is already that small."""
    path = os.path.normpath(path)
    plan = _sized_plan(path, px)
    if plan is None:
        return path
    key, out, fmt = plan
    if os.path.exists(out):
        return out
    img = bpy.data.images.load(path, check_existing=False)
    try:
        w, h = img.size
        if max(w, h) <= px or w == 0:
            _small.add(key)
            return path
        f = px / max(w, h)
        img.scale(max(1, round(w * f)), max(1, round(h * f)))
        img.filepath_raw = out
        img.file_format = fmt
        img.save(quality=92)
        return out
    except Exception as ex:
        print("people: could not resize", path, ex)
        return path
    finally:
        bpy.data.images.remove(img)


def _tree_images(nt, out, seen):
    if nt is None or nt in seen:
        return
    seen.add(nt)
    for n in nt.nodes:
        if n.type == 'TEX_IMAGE' and n.image:
            out.add(n.image)
        elif n.type == 'GROUP':
            _tree_images(n.node_tree, out, seen)


def people_images(objs=None):
    """Images used by people: by the given objects, or by every person in the file."""
    if objs is None:
        objs = [o for o in bpy.data.objects if o.get("people_source") or
                any(c.get("people_id") or c.get("people_walker") for c in o.users_collection)]
    out, seen = set(), set()
    for o in objs:
        for s in getattr(o, "material_slots", ()):
            if s.material and s.material.use_nodes:
                _tree_images(s.material.node_tree, out, seen)
    out |= {i for i in bpy.data.images if i.get("people_original")}
    return out


def fit_images(images, size=None):
    """Point the images at copies of the chosen size, or back at the originals for Full.
    The original path stays on the image, so the size can be changed again later."""
    size = size or texture_size()
    changed = 0
    if size != "FULL":
        todo = []
        for img in images:
            if img is None or img.source != 'FILE' or img.packed_file or img.library:
                continue
            orig = img.get("people_original") or bpy.path.abspath(img.filepath)
            if orig and os.path.exists(orig):
                todo.append(orig)
        _resize_parallel(todo, int(size))
    for img in images:
        if img is None or img.source != 'FILE' or img.packed_file or img.library:
            continue
        orig = img.get("people_original") or bpy.path.abspath(img.filepath)
        if not orig or not os.path.exists(orig):
            continue
        want = orig if size == "FULL" else sized_texture(orig, int(size))
        if os.path.normcase(os.path.normpath(bpy.path.abspath(img.filepath))) != os.path.normcase(os.path.normpath(want)):
            img["people_original"] = orig
            img.filepath = want
            changed += 1
    return changed


# ---------------------------------------------------------------- scanning

def _slug(s):
    return re.sub(r"[^a-z0-9]+", "_", s.lower()).strip("_")


def _person_key(path):
    """Name shared by the high and low versions of one person (rp_x_100k.obj / rp_x_30k.obj)."""
    base = os.path.splitext(os.path.basename(path))[0]
    for _ in range(3):  # Humano_01Business_01_100K_vray -> Humano_01Business_01, 10003_w_Myriam-V-Ray-2 -> 10003_w_Myriam
        base = re.sub(r"[_\-](\d+k|render|vray|v-ray|corona|native|std|octane|mr|arnold|redshift)$", "", base, flags=re.I)
        base = re.sub(r"-\d$", "", base)   # "-2": a copy saved for another version of the application
    base = re.sub(r"_(zup|yup)_[at]$", "", base, flags=re.I)
    base = re.sub(r"_(rigged|posed|animated)_bvz$", "", base, flags=re.I)
    return base


def _detail(path):
    m = re.search(r"(\d+)k", os.path.basename(path).lower())
    return int(m.group(1)) if m else 50


def scan(folders):
    """Find people (and Anima motion clips) under the folders.

    Returns (people, clips, skipped). A person: {key, name, files:{render, proxy}, format, kind,
    folder, root}; kind is posed, rigged or animated."""
    import anima_y
    found, clips, skipped = {}, [], []
    max_files = []
    for root in folders:
        root = os.path.normpath(root)
        if not os.path.isdir(root):
            skipped.append((root, "folder not found")); continue
        for d, dirs, files in os.walk(root):
            dirs[:] = [x for x in dirs if not x.startswith(".")]
            for fn in files:
                if fn.startswith("._"):
                    continue
                low = fn.lower()
                if low.endswith(MAX_EXT):
                    if not any(w in low for w in ("scene", "catalog", "_ani_", "render_default")):
                        max_files.append((root, d, fn))
                    continue
                if not low.endswith(PEOPLE_EXT):
                    continue
                path = os.path.join(d, fn)
                if low.endswith(".y"):
                    try:
                        y = anima_y.YFile(path)
                    except Exception:
                        skipped.append((path, "locked (4D, plays only in Anima)")); continue
                    if y.kind != "Model":
                        clips.append({"path": path, "name": y.description or os.path.splitext(fn)[0]}); continue
                    sk = y.names and any(n.endswith(".skeleton") for n in y.names)
                    key = _person_key(path)
                    found[(root, key.lower())] = {"key": key, "name": key, "format": "y", "kind": "rigged" if sk else "posed",
                                                  "files": {"render": path}, "folder": d, "root": root}
                    continue
                key = _person_key(path)
                k = (root, key.lower())
                kind = "animated" if "_animated_" in low else ("rigged" if "_rigged_" in low else "posed")
                if low.endswith(".fbx") and kind == "posed":
                    # posed FBX copies sit next to OBJ versions; the OBJ is used, the FBX only when alone
                    if any(os.path.exists(os.path.join(d, key + e)) for e in (".obj", ".OBJ")):
                        continue
                    if os.path.splitext(fn)[0].lower() != os.path.basename(d).lower() and \
                            os.path.isdir(os.path.join(os.path.dirname(d), os.path.splitext(fn)[0])):
                        continue  # a stray copy of a neighbour's FBX
                if low.endswith(".fbx") and kind != "posed":
                    if re.search(r"_yup_|_t\.fbx$", low) and any(f.lower().endswith("_zup_a.fbx") for f in files):
                        continue
                e = found.setdefault(k, {"key": key, "name": key, "format": low.rsplit(".", 1)[1], "kind": kind,
                                         "files": {}, "folder": d, "root": root})
                if e["kind"] != kind and kind != "posed":
                    e["kind"] = kind
                cur = e["files"].get("render")
                if cur is not None and (_detail(path) == _detail(cur) or
                                        os.path.basename(path).lower() == os.path.basename(cur).lower()):
                    continue  # another copy of the same file
                if cur is None or _detail(path) > _detail(cur):
                    if cur:
                        e["files"]["proxy"] = cur
                    e["files"]["render"] = path
                elif cur != path:
                    e["files"]["proxy"] = path
    # .max people, for those that exist in no other format (converted when first used)
    norms = {(r, _norm_id(e["key"])) for (r, _), e in found.items()}
    for root, d, fn in max_files:
        path = os.path.join(d, fn)
        key = _person_key(path)
        nk = (root, _norm_id(key))
        if nk in norms:
            continue
        e = found.get((root, "max:" + key.lower()))
        if e is None:
            found[(root, "max:" + key.lower())] = {"key": key, "name": key, "format": "max", "kind": "posed",
                                                     "files": {"render": path}, "folder": d, "root": root}
        else:
            cur = e["files"]["render"]
            if _detail(path) > _detail(cur):
                e["files"]["proxy"], e["files"]["render"] = cur, path
            elif _detail(path) < _detail(cur):
                e["files"]["proxy"] = path
    people, keys = [], set()
    def depth(e):  # a copy tucked deeper inside another library loses to the original
        return os.path.relpath(e["folder"], e["root"]).count(os.sep)
    for e in sorted(found.values(), key=lambda e: (e["key"].lower(), depth(e), e["root"])):
        if _norm_id(e["key"]) in keys:     # the same person copied into two library folders
            skipped.append((e["files"]["render"], "duplicate of a person in another folder")); continue
        keys.add(_norm_id(e["key"])); people.append(e)
    people.sort(key=lambda e: (e["root"], e["key"].lower()))
    for e in people:   # look for textures beside the file that will be used
        e["folder"] = os.path.dirname(e["files"]["render"])
    for e in people:
        e["id"] = _slug(os.path.basename(e["root"]) + "_" + e["key"])
        e["source"] = os.path.basename(e["root"])
    return people, clips, skipped


# ---------------------------------------------------------------- textures

_ROLES = {
    "D": (r"[-_](d|dif|diff|diffuse|albedo|color|col)(0?1)?([-_]?\d+k)?$",),
    "N": (r"[-_](n|norm|normal|nrm)(0?1)?([-_]?\d+k)?$",),
    "G": (r"[-_](gloss|glossiness)([-_]?\d+k)?$",),
    "R": (r"[-_](r|rough|roughness)([-_]?\d+k)?$",),
}
_IMG = (".jpg", ".jpeg", ".png", ".tga", ".tif", ".tiff", ".exr")


def _norm_id(s):
    return re.sub(r"[^a-z0-9]", "", s.lower())


def _sidecar(path):
    """Texture paths written next to an FBX by the BlenderViz export script."""
    j = os.path.splitext(path)[0] + ".textures.json"
    try:
        with open(j, encoding="utf-8") as f:
            data = json.load(f)
        return {k: v for k, v in data.items() if v and (k == "variants" or os.path.exists(v))}
    except Exception:
        return {}


def find_textures(entry, prefer_k=2):
    """{role: path} for the person, looking in its folder, tex/ and Texture Maps/ beside it."""
    for which in ("render", "proxy"):
        f = entry["files"].get(which)
        side = _sidecar(f) if f else {}
        if side.get("D"):
            return {k: v for k, v in side.items() if k in ("D", "N")}
    d = entry.get("source_folder") or entry["folder"]
    up = os.path.dirname(d)
    dirs = [d] + [os.path.join(b, s) for b in (d, up) for s in ("tex", "Texture Maps", "maps", "Maps", "textures")]
    want = _norm_id(entry["key"])
    best = {}
    for dd in dirs:
        if not os.path.isdir(dd):
            continue
        for fn in os.listdir(dd):
            base, ext = os.path.splitext(fn)
            if ext.lower() not in _IMG or fn.startswith("._"):
                continue
            nb = _norm_id(base)
            # the texture belongs to this person when its name starts with the person's id
            stem = re.sub(r"[-_][a-z]+\d{0,2}([-_]?\d+k)?$", "", base.lower())
            sn = _norm_id(stem)
            if len(sn) < 6 or not want.startswith(sn):
                continue
            for role, pats in _ROLES.items():
                if any(re.search(p, base.lower()) for p in pats):
                    m = re.search(r"(\d+)k", base.lower())
                    k = int(m.group(1)) if m else 4
                    score = (abs(k - prefer_k), {".jpg": 0, ".png": 1, ".tga": 2}.get(ext.lower(), 3), len(fn))
                    if "phone" in base.lower() or "source" in base.lower():
                        score = (99,) + score
                    if role not in best or score < best[role][0]:
                        best[role] = (score, os.path.join(dd, fn))
    return {r: v[1] for r, v in best.items()}


def person_material(name, tex):
    mat = bpy.data.materials.new(name)
    nt = mat.node_tree
    bsdf = nt.nodes["Principled BSDF"]
    bsdf.inputs["Roughness"].default_value = 0.65

    def img(path, color=True):
        n = nt.nodes.new("ShaderNodeTexImage")
        n.image = bpy.data.images.load(path, check_existing=True)
        if not color:
            n.image.colorspace_settings.name = "Non-Color"
        return n
    if "D" in tex:
        n = img(tex["D"]); n.location = (-600, 300)
        nt.links.new(n.outputs["Color"], bsdf.inputs["Base Color"])
    if "N" in tex:
        n = img(tex["N"], False); n.location = (-600, -300)
        nm = nt.nodes.new("ShaderNodeNormalMap"); nm.location = (-300, -300)
        nt.links.new(n.outputs["Color"], nm.inputs["Color"]); nt.links.new(nm.outputs["Normal"], bsdf.inputs["Normal"])
    if "G" in tex or "R" in tex:
        n = img(tex.get("R") or tex["G"], False); n.location = (-600, 0)
        if "R" in tex:
            nt.links.new(n.outputs["Color"], bsdf.inputs["Roughness"])
        else:
            inv = nt.nodes.new("ShaderNodeInvert"); inv.location = (-300, 0)
            nt.links.new(n.outputs["Color"], inv.inputs["Color"]); nt.links.new(inv.outputs["Color"], bsdf.inputs["Roughness"])
    return mat


# ---------------------------------------------------------------- import

def _new_objects(before):
    return [o for o in bpy.data.objects if o not in before]


def _world_points(meshes):
    dg = bpy.context.evaluated_depsgraph_get()
    pts = []
    for o in meshes:
        ev = o.evaluated_get(dg)
        me = ev.to_mesh()
        mw = o.matrix_world
        step = max(1, len(me.vertices) // 4000)
        pts += [mw @ me.vertices[i].co for i in range(0, len(me.vertices), step)]
        ev.to_mesh_clear()
    return pts


def _bounds(pts):
    lo = Vector((min(p.x for p in pts), min(p.y for p in pts), min(p.z for p in pts)))
    hi = Vector((max(p.x for p in pts), max(p.y for p in pts), max(p.z for p in pts)))
    return lo, hi


def _fix_units_and_axes(objs, name):
    """Stand the person up (Z up), in metres, feet on the ground, centred.

    The fix goes on a new empty that parents the imported objects, so animation keyed on the
    imported objects cannot undo it. Returns (root empty, scale used, height)."""
    meshes = [o for o in objs if o.type == 'MESH']
    roots = [o for o in objs if o.parent is None or o.parent not in objs]
    root = bpy.data.objects.new(name, None)
    bpy.context.scene.collection.objects.link(root)
    root.empty_display_size = 0.3
    for r in roots:
        mw = r.matrix_world.copy(); r.parent = root; r.matrix_world = mw
    bpy.context.view_layer.update()
    pts = _world_points(meshes)
    arm = next((o for o in objs if o.type == 'ARMATURE'), None)
    head = foot = None
    if arm:
        hb = next((b for b in arm.pose.bones if "head" in b.name.lower() and "end" not in b.name.lower()), None)
        fb = next((b for b in arm.pose.bones if "foot" in b.name.lower() or "toe" in b.name.lower()), None)
        if hb and fb:
            head, foot = arm.matrix_world @ hb.head, arm.matrix_world @ fb.head
    best = None
    for i, rot in enumerate((Matrix(), Matrix.Rotation(math.radians(90), 4, 'X'), Matrix.Rotation(math.radians(-90), 4, 'X'),
                             Matrix.Rotation(math.radians(180), 4, 'X'))):
        r3 = rot.to_3x3()
        if head is not None:
            score = (r3 @ head).z - (r3 @ foot).z
        else:
            zs = [(r3 @ p).z for p in pts]; xs = [(r3 @ p) for p in pts]
            lo, hi = _bounds(xs)
            score = (hi.z - lo.z) - 0.5 * max(hi.x - lo.x, hi.y - lo.y) - i * 1e-3
        if best is None or score > best[0]:
            best = (score, rot)
    rot = best[1]
    lo, hi = _bounds([rot.to_3x3() @ p for p in pts])
    tall = hi.z - lo.z
    scale = 1.0
    if not 1.35 < tall < 2.15:   # adults first; then anything person-sized
        for lo_ok, hi_ok in ((1.35, 2.15), (0.5, 2.4)):
            hit = [s for s in (1.0, 0.01, 2.54, 0.0254, 0.1, 100.0, 10.0, 0.001, 39.37) if lo_ok < tall * s < hi_ok]
            if hit:
                scale = hit[0]; break
    root.matrix_world = Matrix.Scale(scale, 4) @ rot
    bpy.context.view_layer.update()
    lo, hi = _bounds(_world_points(meshes))
    c = (lo + hi) / 2
    root.matrix_world = Matrix.Translation(Vector((-c.x, -c.y, -lo.z))) @ root.matrix_world
    bpy.context.view_layer.update()
    height = hi.z - lo.z
    return root, scale, height


def _align_skinned_meshes(objs):
    """Some FBX files give a skinned mesh an extra turn relative to its armature, so the body lies
    beside its own skeleton. Put such a mesh in the armature's space when that fits the bones better."""
    for o in objs:
        if o.type != 'MESH':
            continue
        mod = next((m for m in o.modifiers if m.type == 'ARMATURE' and m.object), None)
        if mod is None:
            continue
        arm = mod.object
        hip = next((b for b in arm.pose.bones if "hip" in b.name.lower() or "pelvis" in b.name.lower()), None)
        head = next((b for b in arm.pose.bones if "head" in b.name.lower() and "end" not in b.name.lower()), None)
        if hip is None or head is None:
            continue

        def miss():
            bpy.context.view_layer.update()
            lo, hi = _bounds(_world_points([o]))
            top = arm.matrix_world @ head.head
            return ((lo + hi) / 2 - arm.matrix_world @ hip.head).length + abs(hi.z - top.z)
        keep = o.matrix_world.copy()
        before = miss()
        o.matrix_world = arm.matrix_world.copy()
        if miss() >= before:
            o.matrix_world = keep


def import_person(entry, which="render"):
    """Import one scanned person into the current scene. Returns (objects, armature or None)."""
    import viz_people
    path = entry["files"][which]
    if entry["format"] == "y":
        size = texture_size()
        ob, arm, _ = viz_people.import_y(path, "render" if size in ("4096", "FULL") else size)
        objs = [o for o in (ob, arm) if o]
        for o in objs:
            o["people_source"] = path
        if size != "FULL":
            fit_images(people_images(objs), size)
        return objs, arm
    if entry["format"] == "blend":
        # a ready person (the BlenderViz free set): rigged, textured, in metres with Z up
        with bpy.data.libraries.load(path) as (src, dst):
            dst.objects = list(src.objects)
        objs = [o for o in dst.objects if o is not None]
        for o in objs:
            bpy.context.scene.collection.objects.link(o)
        root, scale, height = _fix_units_and_axes(objs, entry["key"])
        root["people_scale"] = scale
        for o in objs:
            o["people_source"] = path
        return [root] + objs, next((o for o in objs if o.type == 'ARMATURE'), None)
    before = set(bpy.data.objects)
    if path.lower().endswith(".obj"):
        bpy.ops.wm.obj_import(filepath=path)
    else:
        bpy.ops.import_scene.fbx(filepath=path, use_anim=(entry["kind"] == "animated"))
    objs = _new_objects(before)
    if not any(o.type == 'MESH' for o in objs):
        raise ValueError("no mesh in the file")
    _align_skinned_meshes(objs)
    root, scale, height = _fix_units_and_axes(objs, entry["key"])
    if not 0.4 < height < 2.4:
        raise ValueError("not a person (%.2f m tall)" % height)
    root["people_scale"] = scale
    tex = find_textures(entry)
    if tex.get("D"):
        mat = person_material(entry["key"], tex)
        for o in objs:
            if o.type == 'MESH':
                # keep extra props (a cup, a bag) with their own material when it has a texture
                own = [s.material for s in o.material_slots if s.material and s.material.node_tree and
                       any(n.type == 'TEX_IMAGE' and n.image and n.image.has_data for n in s.material.node_tree.nodes)]
                if len(o.material_slots) <= 1 or not own:
                    o.data.materials.clear(); o.data.materials.append(mat)
                else:
                    for s in o.material_slots:
                        if s.material not in own:
                            s.material = mat
    arm = next((o for o in objs if o.type == 'ARMATURE'), None)
    for o in objs:
        o["people_source"] = path
    fit_images(people_images(objs))
    return [root] + objs, arm


# ---------------------------------------------------------------- previews

def _thumb_dir():
    return bpy.utils.user_resource('DATAFILES', path=os.path.join("blenderviz_people", "thumbs"), create=True)


_listing = {}


def _listdir(d):
    if d not in _listing:
        try:
            _listing[d] = os.listdir(d)
        except OSError:
            _listing[d] = None
    return _listing[d]


def find_thumbnail(entry):
    """A preview image for the person without converting it: the library's own preview,
    the vendor's picture next to the file, or the thumbnail inside an Anima .y file."""
    own = os.path.join(library_dir(), "previews", entry["id"] + ".png")
    if os.path.exists(own):
        return own
    path = entry["files"]["render"]
    if entry["format"] == "y":
        out = os.path.join(_thumb_dir(), entry["id"] + ".png")
        if not os.path.exists(out):
            try:
                import anima_y
                y = anima_y.YFile(path)
                name = next((n for n in ("thumbnail_0.png", "thumbnail.png") if n in y.names), None)
                if name:
                    with open(out, "wb") as f:
                        f.write(y.read(name))
            except Exception:
                return None
        return out if os.path.exists(out) else None
    want = _norm_id(entry["key"])
    best = None
    d = entry["folder"]
    for depth in range(3):
        names = _listdir(d)
        if names is None:
            break
        for fn in names:
            low = fn.lower()
            if not low.endswith((".jpg", ".jpeg", ".png")) or fn.startswith("._"):
                continue
            stem = low.rsplit(".", 1)[0]
            if stem.endswith(".max"):
                stem = stem[:-4]
            if any(re.search(p, stem) for pats in _ROLES.values() for p in pats) or "mask" in stem:
                continue
            n = _norm_id(_person_key(stem + ".x"))
            if n == want or (n.startswith(want) and len(n) - len(want) <= 3):
                score = (depth, len(n) - len(want), len(fn))
                if best is None or score < best[0]:
                    best = (score, os.path.join(d, fn))
        if best:
            break
        d = os.path.dirname(d)
    return best[1] if best else None

def render_preview(objs, path, size=256):
    sc = bpy.context.scene
    meshes = [o for o in objs if o.type == 'MESH']
    bpy.context.view_layer.update()
    lo, hi = _bounds(_world_points(meshes))
    h = max(hi.z - lo.z, hi.x - lo.x, 0.3)
    cam = bpy.data.objects.new("_pcam", bpy.data.cameras.new("_pcam")); sc.collection.objects.link(cam)
    cam.data.type = 'ORTHO'; cam.data.ortho_scale = h * 1.08
    cam.location = ((lo.x + hi.x) / 2, lo.y - 10, (lo.z + hi.z) / 2); cam.rotation_euler = (math.radians(90), 0, 0)
    sun = bpy.data.objects.new("_psun", bpy.data.lights.new("_psun", 'SUN')); sc.collection.objects.link(sun)
    sun.data.energy = 3.0; sun.rotation_euler = (math.radians(55), 0, math.radians(-30))
    if sc.world is None:
        sc.world = bpy.data.worlds.new("_pworld")
    sc.world.color = (0.45, 0.45, 0.45)
    if sc.world.node_tree:
        sc.world.node_tree.nodes["Background"].inputs[0].default_value = (0.5, 0.5, 0.52, 1)
    sc.camera = cam
    r = sc.render
    r.engine = 'BLENDER_EEVEE'; sc.eevee.taa_render_samples = 16
    r.resolution_x = r.resolution_y = size; r.resolution_percentage = 100
    r.film_transparent = True; r.image_settings.file_format = 'PNG'; r.image_settings.color_mode = 'RGBA'
    r.filepath = path
    bpy.ops.render.render(write_still=True)
    bpy.data.objects.remove(cam); bpy.data.objects.remove(sun)
    return path


def _set_preview(idb, png, size=256):
    img = bpy.data.images.load(png)
    w, h = img.size
    if max(w, h) > size:            # vendor pictures can be thousands of pixels wide
        f = size / max(w, h)
        img.scale(max(1, int(w * f)), max(1, int(h * f)))
        w, h = img.size
    px = list(img.pixels)
    p = idb.preview_ensure()
    p.image_size = (w, h)
    p.image_pixels_float = px
    bpy.data.images.remove(img)


# ---------------------------------------------------------------- catalogs

def _catalog_id(path):
    return str(uuid.uuid5(uuid.NAMESPACE_URL, "blenderviz-people/" + path))


def write_catalogs(lib, paths):
    lines = ["# This is an Asset Catalog Definition file for Blender.", "", "VERSION 1", ""]
    seen = set()
    old = set()
    try:
        with open(os.path.join(lib, "blender_assets.cats.txt"), encoding="utf-8") as f:
            for line in f:
                parts = line.strip().split(":")
                if len(parts) == 3 and not line.startswith("#") and parts[0] != "VERSION 1":
                    old.add(parts[1])
    except OSError:
        pass
    for p in sorted(set(paths) | old):
        parts = p.split("/")
        for i in range(1, len(parts) + 1):
            sub = "/".join(parts[:i])
            if sub in seen:
                continue
            seen.add(sub)
            lines.append("%s:%s:%s" % (_catalog_id(sub), sub, sub.replace("/", "-")))
    with open(os.path.join(lib, "blender_assets.cats.txt"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def catalog_of(entry):
    kind = {"posed": "Posed", "rigged": "Rigged", "animated": "Animated"}[entry["kind"]]
    return "People/%s/%s" % (kind, entry["source"])


# ---------------------------------------------------------------- building

def make_asset(entry, objs, arm, preview_png=None):
    """Put the imported person in one collection marked as an asset. Returns the collection."""
    meshes = [o for o in objs if o.type == 'MESH']
    bpy.context.view_layer.update()
    height = _bounds(_world_points(meshes))[1].z if meshes else 0.0
    col = bpy.data.collections.new(entry["key"])
    for o in objs:
        for c in list(o.users_collection):
            c.objects.unlink(o)
        col.objects.link(o)
    col.asset_mark()
    meta = col.asset_data
    meta.catalog_id = _catalog_id(catalog_of(entry))
    meta.description = "%s person from %s" % (entry["kind"].capitalize(), entry["source"])
    for tag in (entry["kind"], entry["source"]):
        meta.tags.new(tag, skip_if_exists=True)
    low = entry["key"].lower()
    for word, tag in (("dog", "animal"), ("cat0", "animal"), ("wom", "woman"), ("girl", "child"), ("boy", "child"),
                      ("kid", "child"), ("man", "man")):
        if word in low:
            meta.tags.new(tag, skip_if_exists=True); break
    col["people_id"] = entry["id"]
    col["people_kind"] = entry["kind"]
    col["people_source"] = entry["files"]["render"]
    if entry["files"].get("proxy"):
        col["people_proxy"] = entry["files"]["proxy"]
    col["people_height"] = round(height, 3)
    for o in objs:
        if o.type == 'ARMATURE':      # the rig still drives the body, it just isn't drawn
            o.hide_viewport = True; o.hide_render = True
        elif o.type == 'EMPTY':
            o.empty_display_size = 0.0001
    if preview_png:
        _set_preview(col, preview_png)
    return col


def build_one(entry, lib):
    """Import one person, save it as an asset .blend in the library. Runs in a fresh, empty file."""
    bpy.ops.wm.read_factory_settings(use_empty=True)
    t = time.time()
    objs, arm = import_person(entry)
    meshes = [o for o in objs if o.type == 'MESH']
    if not meshes:
        raise ValueError("no mesh")
    col = make_asset(entry, objs, arm)
    bpy.context.scene.collection.children.link(col)
    height = col["people_height"]
    os.makedirs(os.path.join(lib, "previews"), exist_ok=True)
    png = render_preview(objs, os.path.join(lib, "previews", entry["id"] + ".png"))
    _set_preview(col, png)
    out = os.path.join(lib, entry["id"] + ".blend")
    bpy.ops.wm.save_as_mainfile(filepath=out, compress=True)
    return {"id": entry["id"], "s": round(time.time() - t, 1), "height": round(height, 2),
            "polys": sum(len(o.data.polygons) for o in meshes), "rig": arm is not None,
            "textures": sorted({os.path.basename(i.filepath) for i in bpy.data.images if i.source == 'FILE'})[:4]}


def build_library(folders, lib=None, only_new=True, progress=None, limit=None):
    lib = lib or library_dir()
    people, clips, skipped = scan(folders)
    if limit:
        people = people[:limit]
    write_catalogs(lib, [catalog_of(e) for e in people])
    report = {"people": len(people), "clips": len(clips), "skipped": skipped, "built": [], "failed": []}
    with open(os.path.join(lib, "clips.json"), "w", encoding="utf-8") as f:
        json.dump(clips, f, indent=1)
    report["max"] = sum(1 for e in people if e["format"] == "max")
    people = [e for e in people if e["format"] != "max"]
    for i, e in enumerate(people):
        out = os.path.join(lib, e["id"] + ".blend")
        src = e["files"]["render"]
        if progress:
            with open(progress, "w", encoding="utf-8") as f:
                json.dump({"done": i, "total": len(people), "name": e["key"]}, f)
        if only_new and os.path.exists(out) and os.path.getmtime(out) >= os.path.getmtime(src):
            continue
        try:
            report["built"].append(build_one(e, lib))
        except Exception as ex:
            report["failed"].append([e["id"], str(ex)[:300]])
    if progress:
        with open(progress, "w", encoding="utf-8") as f:
            json.dump({"done": len(people), "total": len(people), "name": "", "finished": True,
                       "built": len(report["built"]), "failed": report["failed"]}, f)
    return report


def register_library():
    prefs = bpy.context.preferences
    lib = library_dir()
    libs = prefs.filepaths.asset_libraries
    for l in libs:
        if os.path.normcase(os.path.normpath(l.path)) == os.path.normcase(os.path.normpath(lib)):
            return l
    l = libs.new(name=LIBRARY_NAME, directory=lib)
    l.import_method = 'APPEND'
    prefs.is_dirty = True
    return l


# ---------------------------------------------------------------- operators

class PEOPLE_OT_add_folder(bpy.types.Operator):
    """Add a folder with people (Anima, OBJ or FBX people) to the "My People" library"""
    bl_idname = "people.add_folder"
    bl_label = "Add People Folder"
    directory: StringProperty(subtype='DIR_PATH')

    def execute(self, context):
        s = load_settings()
        d = os.path.normpath(self.directory)
        if d not in s["folders"]:
            s["folders"].append(d)
        save_settings(s)
        return {'FINISHED'}

    def invoke(self, context, event):
        context.window_manager.fileselect_add(self); return {'RUNNING_MODAL'}


class PEOPLE_OT_remove_folder(bpy.types.Operator):
    """Remove the folder from the list (the people already in the library stay until you rebuild)"""
    bl_idname = "people.remove_folder"
    bl_label = "Remove People Folder"
    index: IntProperty()

    def execute(self, context):
        s = load_settings()
        if 0 <= self.index < len(s["folders"]):
            s["folders"].pop(self.index)
        save_settings(s)
        return {'FINISHED'}


_job = {"proc": None, "progress": "", "state": {}}


class PEOPLE_OT_build_library(bpy.types.Operator):
    """Scan the people folders and add new or changed people to the "My People" asset library.
It runs in the background; you can keep working"""
    bl_idname = "people.build_library"
    bl_label = "Update My People"

    _timer = None

    @classmethod
    def poll(cls, context):
        return _job["proc"] is None

    def execute(self, context):
        s = load_settings()
        if not s["folders"]:
            self.report({'WARNING'}, "Add a folder with people first"); return {'CANCELLED'}
        lib = library_dir()
        _job["progress"] = os.path.join(lib, "progress.json")
        code = ("import sys, json, viz_people_library as L; "
                "r = L.build_library(json.loads(sys.argv[-1]), progress=%r); "
                "open(%r, 'w').write(json.dumps(r))" % (_job["progress"], os.path.join(lib, "report.json")))
        args = [bpy.app.binary_path, "-b", "--factory-startup", "--python-expr", code, "--", json.dumps(s["folders"])]
        _job["proc"] = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        _job["state"] = {"done": 0, "total": 0}
        register_library()
        self._timer = context.window_manager.event_timer_add(0.5, window=context.window)
        context.window_manager.modal_handler_add(self)
        return {'RUNNING_MODAL'}

    def modal(self, context, event):
        if event.type != 'TIMER':
            return {'PASS_THROUGH'}
        try:
            with open(_job["progress"], encoding="utf-8") as f:
                _job["state"] = json.load(f)
        except Exception:
            pass
        for a in context.screen.areas:
            if a.type in ('VIEW_3D', 'FILE_BROWSER'):
                a.tag_redraw()
        if _job["proc"].poll() is None:
            return {'PASS_THROUGH'}
        context.window_manager.event_timer_remove(self._timer)
        _job["proc"] = None
        st = _job["state"]
        try:
            bpy.ops.asset.library_refresh()
        except Exception:
            pass
        n = st.get("built", 0)
        self.report({'INFO'}, "My People: %d added or updated" % n + (", %d failed" % len(st["failed"]) if st.get("failed") else ""))
        return {'FINISHED'}


class PEOPLE_OT_cancel_build(bpy.types.Operator):
    """Stop updating the library (people done so far stay in it)"""
    bl_idname = "people.cancel_build"
    bl_label = "Stop"

    def execute(self, context):
        if _job["proc"]:
            _job["proc"].terminate()
        return {'FINISHED'}


class PEOPLE_OT_save_export_script(bpy.types.Operator):
    """Save the export script for people that exist only as .max files. Run it in the application
that made them: it writes FBX files (and where their textures are) that My People can read"""
    bl_idname = "people.save_export_script"
    bl_label = "Save Export Script (.ms)"
    filepath: StringProperty(subtype='FILE_PATH', default="viz_people_export.ms")
    filter_glob: StringProperty(default="*.ms", options={'HIDDEN'})

    def execute(self, context):
        import shutil
        src = os.path.join(os.path.dirname(__file__), "viz_people_export.ms")
        path = bpy.path.ensure_ext(self.filepath, ".ms")
        shutil.copyfile(src, path)
        self.report({'INFO'}, "Saved %s" % path)
        return {'FINISHED'}

    def invoke(self, context, event):
        context.window_manager.fileselect_add(self); return {'RUNNING_MODAL'}


class PEOPLE_OT_open_library(bpy.types.Operator):
    """Open the "My People" folder"""
    bl_idname = "people.open_library"
    bl_label = "Open Library Folder"

    def execute(self, context):
        bpy.ops.wm.path_open(filepath=library_dir())
        return {'FINISHED'}


class PEOPLE_OT_fit_textures(bpy.types.Operator):
    """Give every person in this file textures of the chosen size (the originals are kept, so you can change it again)"""
    bl_idname = "people.fit_textures"
    bl_label = "Apply to This File"
    bl_options = {'REGISTER', 'UNDO'}

    def execute(self, context):
        size = texture_size()
        wm = context.window_manager
        imgs = people_images()
        wm.progress_begin(0, 1)
        try:
            n = fit_images(imgs, size)
        finally:
            wm.progress_end()
        label = dict((k, l) for k, l, _ in TEXTURE_SIZES)[size]
        self.report({'INFO'}, "%d of %d people textures set to %s" % (n, len(imgs), label))
        return {'FINISHED'}


classes = (PEOPLE_OT_fit_textures, PEOPLE_OT_add_folder, PEOPLE_OT_remove_folder, PEOPLE_OT_build_library, PEOPLE_OT_cancel_build,
           PEOPLE_OT_save_export_script, PEOPLE_OT_open_library)


def register():
    for c in classes:
        bpy.utils.register_class(c)


def unregister():
    for c in reversed(classes):
        bpy.utils.unregister_class(c)
