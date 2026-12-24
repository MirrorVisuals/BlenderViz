# SPDX-License-Identifier: GPL-3.0-or-later
"""Build Blender data from a parsed SketchUp model (openskp).

SketchUp stores lengths in inches. Every face becomes triangles (holes included); faces keep
their materials and texture placement as UVs. A component's geometry is one mesh shared by all
its copies (per inherited material), groups and components nest as parented objects, tags
become collections and scenes become cameras.
"""

from __future__ import annotations

import math
import os

import bpy
from mathutils import Color, Matrix, Vector
from mathutils.geometry import tessellate_polygon

INCH = 0.0254

# Length units, in metres. SketchUp keeps geometry in inches and names the unit the model is
# drawn in (its "Units" setting) in the file.
UNIT_METRES = {
    'METERS': 1.0, 'CENTIMETERS': 0.01, 'MILLIMETERS': 0.001,
    'INCHES': INCH, 'FEET': 0.3048, 'YARDS': 0.9144,
}
UNIT_LABELS = {
    'METERS': "Meters", 'CENTIMETERS': "Centimeters", 'MILLIMETERS': "Millimeters",
    'INCHES': "Inches", 'FEET': "Feet", 'YARDS': "Yards",
}


def file_unit(name):
    """SketchUp's unit name ("Meter", "Millimeter", "Feet", ...) -> a UNIT_METRES key, or None."""
    n = (name or "").strip().lower()
    for prefix, key in (("milli", 'MILLIMETERS'), ("centi", 'CENTIMETERS'), ("met", 'METERS'),
                        ("inch", 'INCHES'), ("feet", 'FEET'), ("foot", 'FEET'), ("yard", 'YARDS')):
        if n.startswith(prefix):
            return key
    return None


def unit_scale(units, model_units, scene_length):
    """Multiplier on SketchUp's inches-to-metres, for the chosen file units and the scene's units.

    'AUTO' keeps the model's real size. Any other choice reads the lengths as SketchUp shows them
    (in the model's own unit) as that unit instead: a 3000 mm wall read as Meters is 3000 m.
    ``scene_length`` is the scene's Unit Scale, so one Blender unit can be a millimetre, etc.
    """
    scale = 1.0
    if units in UNIT_METRES:
        shown = UNIT_METRES.get(file_unit(model_units) or 'INCHES')
        scale = UNIT_METRES[units] / shown
    return scale / (scene_length if scene_length and scene_length > 0 else 1.0)
UNTAGGED = {"Layer0", "Untagged", ""}


def _newell(pts):
    nx = ny = nz = 0.0
    n = len(pts)
    for i in range(n):
        a, b = pts[i], pts[(i + 1) % n]
        nx += (a.y - b.y) * (a.z + b.z)
        ny += (a.z - b.z) * (a.x + b.x)
        nz += (a.x - b.x) * (a.y + b.y)
    return Vector((nx, ny, nz))


def _su_basis(n):
    """SketchUp's own texture axes on a plane with normal n (unit)."""
    zx = Vector((-n.y, n.x, 0.0))
    if zx.length < 1e-3:
        return (Vector((1.0, 0.0, 0.0)), Vector((0.0, 1.0, 0.0))) if n.z > 0 else \
            (Vector((-1.0, 0.0, 0.0)), Vector((0.0, 1.0, 0.0)))
    xr = zx.normalized()
    return xr, n.cross(xr)


def _uv_mapper(n, uvm, W, H):
    """A function: point on the face (inches) -> texture UV, as SketchUp places the texture.

    ``uvm`` is the face's 3x3 row-major map from texture space (in tiles) to the face plane,
    or None for the default placement (one tile per W x H inches along SketchUp's axes).
    """
    xr, yr = _su_basis(n)
    if uvm:
        M = list(uvm)
        w = M[8] if abs(M[8]) > 1e-12 else 1.0      # projective (4-pin) maps: the affine part
        ox, oy = M[6] / w, M[7] / w
        ux, uy = W * M[0] / w, W * M[1] / w
        vx, vy = H * M[3] / w, H * M[4] / w
    else:
        ox = oy = 0.0
        ux, uy, vx, vy = W, 0.0, 0.0, H
    det = ux * vy - uy * vx
    if abs(det) < 1e-12:
        det = 1e-12

    def uv(p):
        x = p.dot(xr) - ox
        y = p.dot(yr) - oy
        return ((x * vy - y * vx) / det, (ux * y - uy * x) / det)
    return uv


def _xform(mtx, scale):
    """openskp's 13-number instance matrix (row-major 3x3, translation, scale) -> Matrix.

    Returns (matrix, skewed). Blender objects hold location, rotation and scale only, so a
    skewed SketchUp transform is straightened (axis lengths and handedness kept).
    """
    m = list(mtx or ())
    if len(m) < 13:
        return Matrix.Identity(4), False
    s = m[12] or 1.0
    cols = [Vector((s * m[c], s * m[3 + c], s * m[6 + c])) for c in range(3)]
    lens = [max(c.length, 1e-9) for c in cols]
    dirs = [c / l if c.length > 1e-9 else None for c, l in zip(cols, lens)]
    skewed = None in dirs or any(abs(dirs[i].dot(dirs[j])) > 1e-4
                                  for i, j in ((0, 1), (0, 2), (1, 2)))
    if skewed:
        flip = cols[0].cross(cols[1]).dot(cols[2]) < 0
        x = dirs[0] or Vector((1.0, 0.0, 0.0))
        y = dirs[1] or (Vector((0.0, 1.0, 0.0)) if abs(x.y) < 0.9 else Vector((0.0, 0.0, 1.0)))
        y = y - x * y.dot(x)
        if y.length < 1e-6:
            y = Vector((0.0, 1.0, 0.0)) if abs(x.y) < 0.9 else Vector((0.0, 0.0, 1.0))
            y = y - x * y.dot(x)
        y.normalize()
        z = x.cross(y)
        if flip:
            z.negate()
        cols = [x * lens[0], y * lens[1], z * lens[2]]
    t = Vector((m[9], m[10], m[11])) * (s * INCH * scale)
    return Matrix(((cols[0].x, cols[1].x, cols[2].x, t.x),
                   (cols[0].y, cols[1].y, cols[2].y, t.y),
                   (cols[0].z, cols[1].z, cols[2].z, t.z),
                   (0.0, 0.0, 0.0, 1.0))), skewed


class Settings:
    def __init__(self, scale=1.0, triangulate=True, cameras=True, hidden=True, edges=False,
                 smooth=True, units='AUTO', scene_units=True):
        self.scale = scale              # extra multiplier, on top of the units below
        self.units = units              # 'AUTO' or a UNIT_METRES key
        self.scene_units = scene_units  # follow the scene's Unit Scale
        self.triangulate = triangulate
        self.cameras = cameras
        self.hidden = hidden
        self.edges = edges
        self.smooth = smooth


class SkpImporter:
    def __init__(self, context, path, model, settings: Settings):
        self.context = context
        self.path = path
        self.model = model
        self.s = settings
        self.k = INCH * settings.scale
        self.title = os.path.splitext(os.path.basename(path))[0]
        self.mats = {}            # skp material id -> bpy material (or None)
        self.mat_size = {}        # skp material id -> (W, H) of one texture tile, inches
        self.meshes = {}          # (definition id, inherited material) -> mesh
        self.tags = {}            # tag name -> collection
        self.pictures = {}        # texture file name -> its data
        self.objects = []
        self.n_tris = 0
        self.warnings = []
        self.n_skewed = 0

    # -- materials ---------------------------------------------------------------------------

    def material(self, mid):
        if mid is None:
            return None
        if mid in self.mats:
            return self.mats[mid]
        sm = self.model.materials_by_id.get(mid)
        if sm is None:
            self.mats[mid] = None
            return None
        mat = bpy.data.materials.new(sm.name or "Material")
        color = sm.color or (200, 200, 200, 255)
        rgb = Color([c / 255.0 for c in color[:3]]).from_srgb_to_scene_linear()
        alpha = sm.transparency if sm.transparency is not None else 1.0
        alpha = max(0.0, min(1.0, float(alpha)))
        mat.diffuse_color = (*rgb, alpha)
        if mat.node_tree is None:
            mat.use_nodes = True
        nt = mat.node_tree
        bsdf = next((n for n in nt.nodes if n.type == "BSDF_PRINCIPLED"), None)
        if bsdf is not None:
            bsdf.inputs["Base Color"].default_value = (*rgb, 1.0)
            if alpha < 1.0:
                bsdf.inputs["Alpha"].default_value = alpha
        if alpha < 1.0:
            try:
                mat.surface_render_method = 'BLENDED'
            except (AttributeError, TypeError):
                pass
        tex = sm.texture
        if tex is not None and tex.data:
            img = self.image(sm.name or "Texture", tex)
            if img is not None:
                node = nt.nodes.new("ShaderNodeTexImage")
                node.image = img
                node.location = (-340, 300)
                if bsdf is not None:
                    nt.links.new(node.outputs["Color"], bsdf.inputs["Base Color"])
                    if alpha >= 1.0 and img.depth in (32, 64, 128) and img.alpha_mode != 'NONE':
                        nt.links.new(node.outputs["Alpha"], bsdf.inputs["Alpha"])
                nt.nodes.active = node
                W = float(tex.width or 0.0)
                H = float(tex.height or 0.0)
                if W <= 0.0:
                    W = 39.37007874                 # 1 m
                if H <= 0.0:
                    H = W * img.size[1] / img.size[0] if img.size[0] else W
                self.mat_size[mid] = (W, H)
        self.mats[mid] = mat
        return mat

    def image(self, name, tex):
        fn = os.path.basename(tex.filename or "") or (name + ".png")
        # Different pictures of the same name (SketchUp has many called "texture.jpg").
        stem, ext = os.path.splitext(fn)
        n = 1
        while self.pictures.setdefault(fn.lower(), tex.data) != tex.data:
            n += 1
            fn = "%s-%d%s" % (stem, n, ext)
        folder = os.path.join(bpy.app.tempdir or os.path.dirname(self.path), "skp_textures")
        try:
            os.makedirs(folder, exist_ok=True)
            fp = os.path.join(folder, fn)
            with open(fp, "wb") as fh:
                fh.write(tex.data)
            img = bpy.data.images.load(fp, check_existing=False)
            img.name = fn
            img.pack()
            img.filepath = "//textures/" + fn
            return img
        except Exception as ex:  # an unreadable image must not stop the import
            self.warnings.append(f"Texture {fn} could not be read ({ex})")
            return None

    # -- collections (tags) ------------------------------------------------------------------

    def tag(self, name):
        if not name or name in UNTAGGED:
            return None
        col = self.tags.get(name)
        if col is None:
            col = bpy.data.collections.new(name)
            self.root_col.children.link(col)
            self.tags[name] = col
        return col

    def link(self, ob, col):
        (col or self.root_col).objects.link(ob)
        self.objects.append(ob)

    # -- geometry ----------------------------------------------------------------------------

    @staticmethod
    def loop_vertex_ids(loop, edges):
        out = []
        for eid, orient in loop:
            e = edges.get(eid)
            if e is not None:
                out.append(e.v1_id if orient >= 0 else e.v2_id)
        # drop repeats (closing vertex, zero-length edges)
        clean = []
        for v in out:
            if not clean or clean[-1] != v:
                clean.append(v)
        if len(clean) > 1 and clean[0] == clean[-1]:
            clean.pop()
        return clean

    def build_mesh(self, d, inherit, name):
        k = self.k
        index = {}
        coords = []
        for v in d.vertices.values():
            index[v.id] = len(coords)
            coords.append(Vector((v.x, v.y, v.z)))
        polys, poly_mats, loop_uvs = [], [], []
        slots = []
        slot_of = {}
        hard = set()
        for e in d.edges.values():
            if not (e.soft or e.smooth or e.hidden):
                a, b = index.get(e.v1_id), index.get(e.v2_id)
                if a is not None and b is not None and a != b:
                    hard.add((a, b) if a < b else (b, a))
        used_edges = set()
        for f in d.faces.values():
            if not f.loops:
                continue
            front = f.material_id is not None
            mid = f.material_id if front else (f.back_material_id if f.back_material_id is not None
                                               else inherit)
            loops = []
            for lp in f.loops:
                vs = [index[x] for x in self.loop_vertex_ids(lp, d.edges) if x in index]
                if len(vs) >= 3:
                    loops.append(vs)
            if not loops:
                continue
            n = _newell([coords[i] for i in loops[0]])
            if n.length < 1e-12:
                continue
            n.normalize()
            if f.normal is not None:
                fn = Vector(f.normal)
                if fn.length > 0.5 and fn.dot(n) < 0:
                    n.negate()
            for lp in loops:
                for i in range(len(lp)):
                    a, b = lp[i], lp[(i + 1) % len(lp)]
                    used_edges.add((a, b) if a < b else (b, a))
            mat = self.material(mid)
            # Faces without a material get an empty slot, not the material of the others.
            key = mat.name if mat is not None else None
            slot = slot_of.get(key)
            if slot is None:
                slot = slot_of[key] = len(slots)
                slots.append(mat)
            uv = None
            if mid in self.mat_size:
                W, H = self.mat_size[mid]
                uvm = f.uv_transform if front else f.uv_transform_back
                try:
                    uv = _uv_mapper(n, uvm, W, H)
                except (ValueError, ZeroDivisionError):
                    uv = None
            if not self.s.triangulate and len(loops) == 1 and len(set(loops[0])) == len(loops[0]):
                tris = [loops[0] if _newell([coords[i] for i in loops[0]]).dot(n) >= 0
                        else list(reversed(loops[0]))]
            else:
                flat = [i for lp in loops for i in lp]
                try:
                    found = tessellate_polygon([[coords[i] for i in lp] for lp in loops])
                except Exception:
                    found = []
                tris = []
                for t in found:
                    tri = [flat[t[0]], flat[t[1]], flat[t[2]]]
                    if tri[0] == tri[1] or tri[1] == tri[2] or tri[0] == tri[2]:
                        continue        # a loop that visits a vertex twice: skip the sliver
                    a, b, c = (coords[i] for i in tri)
                    if (b - a).cross(c - a).dot(n) < 0:
                        tri.reverse()
                    tris.append(tri)
            for tri in tris:
                polys.append(tri)
                poly_mats.append(slot)
                loop_uvs.extend(uv(coords[i]) if uv else (0.0, 0.0) for i in tri)
            self.n_tris += len(tris)
        loose = []
        if self.s.edges:
            for e in d.edges.values():
                a, b = index.get(e.v1_id), index.get(e.v2_id)
                if a is None or b is None or a == b or e.hidden:
                    continue
                key = (a, b) if a < b else (b, a)
                if key not in used_edges:
                    loose.append(key)
        # Only the vertices that are used.
        used = sorted({i for p in polys for i in p} | {i for e in loose for i in e})
        remap = {old: new for new, old in enumerate(used)}
        me = bpy.data.meshes.new(name)
        me.from_pydata([tuple(coords[i] * k) for i in used],
                       [(remap[a], remap[b]) for a, b in loose],
                       [[remap[i] for i in p] for p in polys])
        if slots != [None]:
            for mat in slots:
                me.materials.append(mat)
        if polys:
            me.polygons.foreach_set("material_index", poly_mats)
            if self.mat_size:
                layer = me.uv_layers.new(name="UVMap")
                flat_uv = [c for pair in loop_uvs for c in pair]
                layer.data.foreach_set("uv", flat_uv)
            if self.s.smooth:
                # Smooth shading across SketchUp's soft and smooth edges only: the hard edges and
                # the edges between differently facing triangles of one face stay crisp.
                me.polygons.foreach_set("use_smooth", [True] * len(me.polygons))
                inv = {v: k for k, v in remap.items()}
                sharp = []
                for e in me.edges:
                    a, b = inv[e.vertices[0]], inv[e.vertices[1]]
                    sharp.append(((a, b) if a < b else (b, a)) in hard)
                attr = me.attributes.get("sharp_edge") or me.attributes.new("sharp_edge", 'BOOLEAN', 'EDGE')
                attr.data.foreach_set("value", sharp)
        me.validate()
        me.update()
        return me

    def mesh_for(self, d, inherit, name):
        uses_inherit = any(f.material_id is None and f.back_material_id is None
                           for f in d.faces.values())
        key = (d.id, inherit if uses_inherit else None)
        me = self.meshes.get(key)
        if me is None:
            me = self.build_mesh(d, inherit, name)
            self.meshes[key] = me
        return me

    # -- entities ----------------------------------------------------------------------------

    def place(self, inst, parent, col, inherit, depth=0, hidden=False):
        """``hidden``: inside something that is hidden, and with it so is this."""
        d = self.model.definitions.get(inst.ref_idx)
        if d is None or depth > 64:
            return None
        if inst.hidden and not self.s.hidden:
            return None
        mid = inst.material_id if inst.material_id is not None else inherit
        col = self.tag(inst.layer) or col
        name = (inst.name or d.name or ("Group" if d.is_group else "Component")).strip() or "Group"
        me = self.mesh_for(d, mid, d.name or name) if (d.faces or (self.s.edges and d.edges)) else None
        ob = bpy.data.objects.new(name, me)
        if me is None:
            ob.empty_display_type = 'PLAIN_AXES'
            ob.empty_display_size = 0.1
        self.link(ob, col)
        ob.parent = parent
        ob.matrix_parent_inverse = Matrix.Identity(4)
        mtx, skewed = _xform(inst.matrix, self.s.scale)
        ob.matrix_basis = mtx
        if skewed:
            self.n_skewed += 1
        hidden = hidden or inst.hidden
        if hidden:
            ob.hide_viewport = True
            ob.hide_render = True
        if not d.is_group and d.name:
            ob["skp_definition"] = d.name
        for kid in d.instances:
            # What is inside a component on a hidden tag is hidden with it, whatever its own tag.
            tag_hidden = inst.layer in self.hidden_tags and kid.layer not in UNTAGGED and kid.layer != inst.layer
            self.place(kid, ob, col, mid, depth + 1, hidden or tag_hidden)
        return ob

    def cameras(self, parent):
        made = 0
        for p in self.model.pages:
            if p.eye is None or p.target is None:
                continue
            eye = Vector(p.eye) * self.k
            tgt = Vector(p.target) * self.k
            look = tgt - eye
            if look.length < 1e-9:
                continue
            up = Vector(p.up) if p.up else Vector((0.0, 0.0, 1.0))
            cam = bpy.data.cameras.new(p.name or "Scene")
            cam.sensor_fit = 'VERTICAL'
            if p.parallel:
                cam.type = 'ORTHO'
                cam.ortho_scale = max(p.ortho_height * self.k, 1e-3)
            else:
                cam.angle_y = math.radians(p.fov or 35.0)
            ob = bpy.data.objects.new(p.name or "Scene", cam)
            self.cam_col.objects.link(ob)
            self.objects.append(ob)
            z = -look.normalized()
            x = up.cross(z)
            if x.length < 1e-6:
                x = Vector((1.0, 0.0, 0.0)) if abs(z.x) < 0.9 else Vector((0.0, 1.0, 0.0))
                x = x - z * x.dot(z)
            x.normalize()
            y = z.cross(x)
            m = Matrix((x, y, z)).transposed().to_4x4()
            m.translation = eye
            ob.matrix_world = m
            ob.parent = parent
            ob.matrix_parent_inverse = Matrix.Identity(4)
            if self.context.scene.camera is None:
                self.context.scene.camera = ob
            made += 1
        return made

    # -- the whole file ----------------------------------------------------------------------

    def run(self):
        model = self.model
        scene = self.context.scene
        self.root_col = bpy.data.collections.new(self.title)
        scene.collection.children.link(self.root_col)
        top = bpy.data.objects.new(self.title, None)
        top.empty_display_type = 'PLAIN_AXES'
        top.empty_display_size = 0.5
        self.link(top, None)
        root = model.root
        if root.faces or (self.s.edges and root.edges):
            me = self.build_mesh(root, None, self.title)
            ob = bpy.data.objects.new(self.title + " Geometry", me)
            self.link(ob, None)
            ob.parent = top
        for l in model.layers:
            self.tag(l.name)
        self.hidden_tags = {l.name for l in model.layers if l.hidden}
        wm = self.context.window_manager
        wm.progress_begin(0, max(len(root.instances), 1))
        for i, inst in enumerate(root.instances):
            self.place(inst, top, None, None)
            wm.progress_update(i)
        wm.progress_end()
        n_cams = 0
        if self.s.cameras and model.pages:
            self.cam_col = bpy.data.collections.new("Scenes")
            self.root_col.children.link(self.cam_col)
            n_cams = self.cameras(top)
        # Tags that are hidden in SketchUp start hidden.
        view_layer = self.context.view_layer
        root_lc = None
        for lc in view_layer.layer_collection.children:
            if lc.collection == self.root_col:
                root_lc = lc
        for l in model.layers:
            col = self.tags.get(l.name)
            if col is None:
                continue
            if not col.objects and not col.children:
                bpy.data.collections.remove(col)
                del self.tags[l.name]
                continue
            if l.hidden:
                col.hide_render = True      # the eye below only counts in the viewport
                lc = root_lc.children.get(col.name) if root_lc is not None else None
                if lc is not None:
                    lc.hide_viewport = True
        if self.n_skewed:
            self.warnings.append(f"{self.n_skewed} skewed component copies were straightened")
        for ob in self.context.selected_objects:
            ob.select_set(False)
        top.select_set(True)
        view_layer.objects.active = top
        return {
            "objects": len(self.objects),
            "triangles": self.n_tris,
            "meshes": len(self.meshes) + (1 if root.faces else 0),
            "materials": sum(1 for m in self.mats.values() if m is not None),
            "tags": len(self.tags),
            "cameras": n_cams,
            "version": str(model.version),
        }


def import_skp(context, path, settings: Settings):
    import openskp
    skp = openskp.SkpFile.open(path)
    model = skp.parse()
    import copy
    scene_length = context.scene.unit_settings.scale_length if settings.scene_units else 1.0
    s = copy.copy(settings)
    s.scale = settings.scale * unit_scale(settings.units, model.units, scene_length)
    imp = SkpImporter(context, path, model, s)
    result = imp.run()
    result["warnings"] = imp.warnings
    result["file_units"] = UNIT_LABELS.get(file_unit(model.units), model.units or "unknown")
    return result
