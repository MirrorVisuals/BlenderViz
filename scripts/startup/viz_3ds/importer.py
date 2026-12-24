# SPDX-FileCopyrightText: 2026 Mirror Visuals
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Build Blender objects from a .3ds file."""

import math
import os

import bpy
import numpy as np
from mathutils import Matrix, Vector

from .common import DUMMY, NO_PARENT, aim, rigid, rotation_from_track, to_linear, unit_scale
from .reader import read_3ds

LIGHT_WATTS = 1000.0  # A light of multiplier 1; the format has no physical light units.


class Settings:
    def __init__(self, units='METERS', scene_units=True, weld=True, hierarchy=True, cameras=True,
                 lights=True, hidden=True):
        self.units = units
        self.scene_units = scene_units
        self.weld = weld
        self.hierarchy = hierarchy
        self.cameras = cameras
        self.lights = lights
        self.hidden = hidden


def mesh_matrix(ob):
    """The mesh's own axes and origin, or None when the file has none that can be used."""
    if ob.matrix is None:
        return None
    x, y, z, o = ob.matrix.tolist()
    m = Matrix(((x[0], y[0], z[0], o[0]), (x[1], y[1], z[1], o[1]), (x[2], y[2], z[2], o[2]), (0, 0, 0, 1)))
    return m if abs(m.determinant()) > 1e-20 else None


def apply_matrix(m, co):
    a = np.array(m, dtype=np.float64)
    return co @ a[:3, :3].T + a[:3, 3]


def weld_positions(verts, faces):
    """Join vertices in the same place, as the format splits them along UV seams.

    A face on the same vertices as another (two-sided or doubled models) goes to a layer of its
    own, as a mesh cannot have both: vertex numbers are ``layer * len(verts) + vertex``.
    """
    _, first, inverse = np.unique(verts + 0.0, axis=0, return_index=True, return_inverse=True)
    welded = first[inverse.reshape(-1)][faces].astype(np.int64)
    keys = np.sort(welded, axis=1)
    order = np.lexsort(keys.T)
    keys = keys[order]
    start = np.concatenate(([True], (keys[1:] != keys[:-1]).any(axis=1)))
    place = np.arange(len(order))
    layer = np.empty(len(order), np.int64)
    layer[order] = place - place[start][np.cumsum(start) - 1]
    collapsed = (welded[:, 0] == welded[:, 1]) | (welded[:, 1] == welded[:, 2]) | (welded[:, 0] == welded[:, 2])
    layer[collapsed] = 0
    return welded + layer[:, None] * len(verts)


class Importer:
    def __init__(self, context, path, settings):
        self.context = context
        self.path = path
        self.s = settings
        length = context.scene.unit_settings.scale_length if settings.scene_units else 1.0
        self.k = unit_scale(settings.units, length)
        self.materials = {}
        self.images = {}
        self.missing = set()
        self.files = None
        self.triangles = 0
        self.world = {}  # Object -> the matrix it was placed with.
        self.lo = np.full(3, np.inf)
        self.hi = np.full(3, -np.inf)

    # -- Materials.

    def find_file(self, name):
        """The texture next to the model, whatever its case or old 8.3 file name."""
        base = name.replace("\\", "/").rsplit("/", 1)[-1].lower()
        if self.files is None:
            self.files = {}
            root = os.path.dirname(os.path.abspath(self.path))
            seen = 0
            for folder, dirs, names in os.walk(root):
                depth = os.path.relpath(folder, root).count(os.sep) + (folder != root)
                if depth >= 2:
                    dirs.clear()
                for n in names:
                    self.files.setdefault(n.lower(), os.path.join(folder, n))
                seen += len(names) + 1
                if seen > 20000:  # A model in a huge folder: do not search the whole disk.
                    break
        if base in self.files:
            return self.files[base]
        stem, ext = os.path.splitext(base)
        if len(stem) == 8:
            short = stem.split("~")[0]
            found = [p for n, p in self.files.items()
                     if os.path.splitext(n)[1][:4] == ext and n.replace(" ", "").startswith(short.replace(" ", ""))]
            if len(found) == 1:
                return found[0]
        if os.path.isabs(name) and os.path.isfile(name) and not name.startswith(("\\\\", "//")):
            return name
        return None

    def image(self, name, data):
        key = (name.lower(), data)
        if key in self.images:
            return self.images[key]
        img = None
        found = self.find_file(name)
        if found:
            try:
                img = bpy.data.images.load(found)
            except RuntimeError:
                found = None
        if not found:
            # An empty image with the path, so File > External Data > Find Missing Files works.
            base = name.replace("\\", "/").rsplit("/", 1)[-1]
            self.missing.add(base)
            img = bpy.data.images.new(base, 1, 1)
            img.source = 'FILE'
            img.filepath = os.path.join(os.path.dirname(os.path.abspath(self.path)), base)
        if data:
            img.colorspace_settings.is_data = True
        self.images[key] = img
        return img

    def material(self, name):
        if name not in self.materials:  # Used by faces but not described in the file.
            self.materials[name] = bpy.data.materials.new(name or "Material")
        return self.materials[name]

    def make_material(self, src):
        mat = bpy.data.materials.new(src.name or "Material")
        self.materials.setdefault(src.name, mat)
        tree = mat.node_tree
        nodes, links = tree.nodes, tree.links
        bsdf = next(n for n in nodes if n.type == 'BSDF_PRINCIPLED')
        color = (*to_linear(src.diffuse), 1.0)
        alpha = min(max(1.0 - src.transparency, 0.0), 1.0)
        mat.diffuse_color = (*color[:3], alpha)
        bsdf.inputs["Base Color"].default_value = color
        bsdf.inputs["Alpha"].default_value = alpha
        if src.shininess is not None:
            rough = min(max(1.0 - src.shininess, 0.0), 1.0)
            bsdf.inputs["Roughness"].default_value = rough
            mat.roughness = rough
        if src.self_illum > 0.0:
            bsdf.inputs["Emission Color"].default_value = color
            bsdf.inputs["Emission Strength"].default_value = src.self_illum

        def texture(t, row, data=True):
            tex = nodes.new("ShaderNodeTexImage")
            tex.location = (-650, 300 - 320 * row)
            tex.image = self.image(t.file, data)
            if t.tiling & 0x10:  # Decal: no tiling.
                tex.extension = 'CLIP'
            elif t.tiling & 0x02:
                tex.extension = 'MIRROR'
            if t.scale != [1.0, 1.0] or t.offset != [0.0, 0.0] or t.angle:
                uv = nodes.new("ShaderNodeTexCoord")
                uv.location = (-1100, 300 - 320 * row)
                mapping = nodes.new("ShaderNodeMapping")
                mapping.location = (-900, 300 - 320 * row)
                mapping.inputs["Location"].default_value = (*t.offset, 0.0)
                mapping.inputs["Rotation"].default_value = (0.0, 0.0, math.radians(t.angle))
                mapping.inputs["Scale"].default_value = (*t.scale, 1.0)
                links.new(uv.outputs["UV"], mapping.inputs["Vector"])
                links.new(mapping.outputs["Vector"], tex.inputs["Vector"])
            return tex

        maps = src.maps
        base = maps.get("diffuse") or maps.get("diffuse2")
        if base:
            tex = texture(base, 0, data=False)
            if 0.0 <= base.amount < 0.995:
                mix = nodes.new("ShaderNodeMix")
                mix.data_type = 'RGBA'
                mix.location = (-250, 300)
                mix.inputs["Factor"].default_value = base.amount
                mix.inputs[6].default_value = color
                links.new(tex.outputs["Color"], mix.inputs[7])
                links.new(mix.outputs[2], bsdf.inputs["Base Color"])
            else:
                links.new(tex.outputs["Color"], bsdf.inputs["Base Color"])
        if "opacity" in maps:
            t = maps["opacity"]
            from_alpha = bool(t.tiling & 0x40)
            tex = texture(t, 1)
            links.new(tex.outputs["Alpha" if from_alpha else "Color"], bsdf.inputs["Alpha"])
        if "bump" in maps:
            tex = texture(maps["bump"], 2)
            bump = nodes.new("ShaderNodeBump")
            bump.location = (-250, -340)
            bump.inputs["Strength"].default_value = min(abs(maps["bump"].amount), 1.0)
            bump.invert = maps["bump"].amount < 0
            links.new(tex.outputs["Color"], bump.inputs["Height"])
            links.new(bump.outputs["Normal"], bsdf.inputs["Normal"])

    # -- Meshes.

    def mesh(self, src, to_local):
        """Mesh data of a file object. ``to_local`` goes from file coordinates to the object's."""
        co = src.verts.astype(np.float64)
        faces = src.faces if len(co) else src.faces[:0]
        ok = (faces < len(co)).all(axis=1)
        ok &= (faces[:, 0] != faces[:, 1]) & (faces[:, 1] != faces[:, 2]) & (faces[:, 0] != faces[:, 2])
        corners = faces  # Vertex of each corner before welding, for its UV.
        if self.s.weld and len(faces):
            safe = np.where(ok[:, None], faces, 0)
            faces = np.where(ok[:, None], weld_positions(src.verts, safe), 0)
            ok &= (faces[:, 0] != faces[:, 1]) & (faces[:, 1] != faces[:, 2]) & (faces[:, 0] != faces[:, 2])
        material = np.full(len(faces), -1, np.int32)
        names = []
        for name, index in src.groups:
            if name not in names:
                names.append(name)
            material[index[index < len(faces)]] = names.index(name)
        faces, corners, material = faces[ok], corners[ok], material[ok]
        smooth = src.smooth[:len(ok)][ok] if src.smooth is not None else np.zeros(len(faces), np.uint32)

        if self.s.weld and len(faces):  # Leave out the vertices that were joined to others.
            used, inverse = np.unique(faces, return_inverse=True)
            faces = inverse.reshape(-1, 3)
            co = co[used % len(co)]

        me = bpy.data.meshes.new(src.name)
        n = len(faces)
        me.vertices.add(len(co))
        me.vertices.foreach_set("co", (apply_matrix(to_local, co) * self.k).astype(np.float32).ravel())
        if n:
            me.loops.add(n * 3)
            me.loops.foreach_set("vertex_index", faces.astype(np.int32).ravel())
            me.polygons.add(n)
            me.polygons.foreach_set("loop_start", np.arange(0, n * 3, 3, dtype=np.int32))
            if names:
                if (material < 0).any():
                    material[material < 0] = len(names)
                    names.append(None)
                me.polygons.foreach_set("material_index", material)
            me.polygons.foreach_set("use_smooth", smooth != 0)
        for name in names:
            me.materials.append(None if name is None else self.material(name))
        me.update(calc_edges=True)
        if n and src.uvs is not None and len(src.uvs):
            uv = src.uvs
            if len(uv) < len(src.verts):
                uv = np.vstack((uv, np.zeros((len(src.verts) - len(uv), 2), np.float32)))
            layer = me.uv_layers.new(name="UVMap", do_init=False)
            layer.uv.foreach_set("vector", uv[corners.ravel()].astype(np.float32).ravel())
        if n and (smooth != 0).any():
            self.sharp_edges(me, smooth)
        me.validate()
        self.triangles += n
        if len(co):
            world = src.verts * self.k
            self.lo = np.minimum(self.lo, world.min(0))
            self.hi = np.maximum(self.hi, world.max(0))
        return me

    @staticmethod
    def sharp_edges(me, smooth):
        """An edge is smooth where its faces have a smoothing group in common."""
        edge = np.empty(len(me.loops), np.int32)
        me.loops.foreach_get("edge_index", edge)
        groups = np.repeat(smooth, 3).astype(np.uint32)
        common = np.full(len(me.edges), 0xFFFFFFFF, np.uint32)
        np.bitwise_and.at(common, edge, groups)
        sharp = common == 0
        if sharp.any():
            attr = me.attributes.new("sharp_edge", 'BOOLEAN', 'EDGE')
            attr.data.foreach_set("value", sharp)

    # -- Objects.

    def add(self, name, data, matrix, parent=None, hidden=False):
        """Link an object at a matrix in Blender units."""
        ob = bpy.data.objects.new(name, data)
        self.col.objects.link(ob)
        if parent is not None:
            ob.parent = parent
            ob.matrix_basis = self.world[parent].inverted_safe() @ matrix
        else:
            ob.matrix_basis = matrix
        self.world[ob] = matrix
        if hidden:
            self.hide.append(ob)
        return ob

    def scaled(self, m):
        m = m.copy()
        m.translation *= self.k
        return m

    def node_matrices(self, nodes):
        by_id = {n.id: n for n in reversed(nodes)}
        out = {}
        for start in nodes:
            chain, n = [], start
            while n is not None and n not in out and n not in chain:
                chain.append(n)
                n = by_id.get(n.parent) if n.parent != NO_PARENT else None
            for n in reversed(chain):
                own = Matrix.LocRotScale(Vector(n.pos), rotation_from_track(n.rot), Vector(n.scale))
                up = by_id.get(n.parent) if n.parent != NO_PARENT else None
                out[n] = out[up] @ own if up in out else own
        return out

    def place_meshes(self, scene):
        meshes = {}
        for ob in scene.objects:
            if ob.kind == 'MESH' and (self.s.hidden or not ob.hidden):
                meshes.setdefault(ob.name, []).append(ob)
        nodes = [n for n in scene.nodes if n.tag == 0xB002]
        world = self.node_matrices(nodes)

        # The first node of a mesh is the mesh itself, the others are instances of it.
        main, instances = {}, []
        for n in sorted(nodes, key=lambda n: bool(n.instance)):
            if n.name in meshes:
                if n.name in main:
                    instances.append(n)
                else:
                    main[n.name] = n

        made = {}  # Node -> object.
        built = []  # Node or None, name, data, matrix, hidden.
        base = {}
        for name, group in meshes.items():
            for i, src in enumerate(group):
                m = mesh_matrix(src) or Matrix()
                node = main.get(name) if i == 0 else None
                place = rigid(m)
                if node is not None:
                    # Vertices are stored where the mesh stands. The node adds its pivot, if it
                    # agrees on the place (an animated file can start in another pose).
                    drawn = world[node] @ Matrix.Translation(-Vector(node.pivot)) @ m.inverted()
                    if len(src.verts):
                        v = src.verts.astype(np.float64)
                        size = max(np.ptp(v, axis=0).max(), 1e-6)
                        if np.abs(apply_matrix(drawn, v) - v).max() < size * 1e-3 + 1e-4:
                            place = rigid(world[node])
                me = self.mesh(src, place.inverted())
                built.append((node, src.name, me, place, src.hidden))
                if i == 0:
                    base[name] = (m, place, me)
        for n in instances:
            m, place, me = base[n.name]
            drawn = world[n] @ Matrix.Translation(-Vector(n.pivot)) @ m.inverted() @ place
            plain = Matrix.LocRotScale(*drawn.decompose())
            size = max((v for row in drawn.to_3x3() for v in map(abs, row)), default=1.0)
            if max(abs(a - b) for ra, rb in zip(plain, drawn) for a, b in zip(ra[:3], rb[:3])) > 1e-4 * size:
                # Skewed, which an object cannot be: give it its own mesh.
                plain = rigid(drawn)
                me = me.copy()
                skew = plain.inverted() @ drawn
                skew.translation *= self.k
                me.transform(skew)
                if skew.determinant() < 0:
                    me.flip_normals()
            built.append((n, n.instance or n.name, me, plain, False))

        for n in nodes:
            if n.name == DUMMY and self.s.hierarchy:
                built.append((n, n.instance or "Dummy", None, rigid(world[n]), False))

        by_id = {n.id: n for n in reversed(nodes)}
        for node, name, me, matrix, hidden in built:
            ob = self.add(name, me, self.scaled(matrix), hidden=hidden)
            if me is None:
                ob.empty_display_size = 0.25
            if node is not None:
                made[node] = ob
        if self.s.hierarchy:
            for node, ob in made.items():
                up, seen = node, {node}
                while up is not None:
                    up = by_id.get(up.parent) if up.parent != NO_PARENT else None
                    if up in seen:
                        up = None  # A loop in a damaged file.
                    if up is None or up in made:
                        break
                    seen.add(up)
                if up is not None and not self.is_above(ob, made[up]):
                    ob.parent = made[up]
                    ob.matrix_basis = self.world[made[up]].inverted_safe() @ self.world[ob]

    @staticmethod
    def is_above(ob, other):
        while other is not None:
            if other == ob:
                return True
            other = other.parent
        return False

    def camera(self, src):
        cam = bpy.data.cameras.new(src.name)
        if src.lens > 0:
            # The "lens" is 2400 / field of view in degrees.
            cam.angle = math.radians(min(max(2400.0 / src.lens, 1.0), 170.0))
        cam.clip_end = max(cam.clip_end, 1000.0)
        self.add(src.name, cam, self.scaled(aim(src.location, src.target, src.roll)), hidden=src.hidden)

    def light(self, src):
        light = bpy.data.lights.new(src.name, 'SPOT' if src.target else 'POINT')
        light.color = to_linear(src.color)
        light.energy = LIGHT_WATTS * src.multiplier
        matrix = Matrix.Translation(Vector(src.location))
        if src.target:
            falloff = min(max(src.falloff, 1.0), 179.0)
            light.spot_size = math.radians(falloff)
            light.spot_blend = min(max(1.0 - src.hotspot / falloff, 0.0), 1.0)
            matrix = aim(src.location, src.target, 0.0)
        self.add(src.name, light, self.scaled(matrix), hidden=src.hidden or src.off)

    def run(self):
        scene = read_3ds(self.path)
        self.hide = []
        title = os.path.splitext(os.path.basename(self.path))[0]
        self.col = bpy.data.collections.new(title)
        self.context.scene.collection.children.link(self.col)
        for m in scene.materials:
            self.make_material(m)
        self.place_meshes(scene)
        for ob in scene.objects:
            if ob.hidden and not self.s.hidden:
                continue
            if ob.kind == 'CAMERA' and self.s.cameras:
                self.camera(ob)
            elif ob.kind == 'LIGHT' and self.s.lights:
                self.light(ob)
        self.context.view_layer.update()
        layer = self.context.view_layer
        for ob in layer.objects.selected:
            ob.select_set(False)
        for ob in self.world:
            if ob.name in layer.objects:
                ob.select_set(True)
        for ob in self.hide:
            if ob.name in layer.objects:
                ob.hide_set(True)
        warnings = list(scene.warnings)
        if self.missing:
            names = sorted(self.missing)
            warnings.append("%d textures not found: %s%s" % (
                len(names), ", ".join(names[:4]), "..." if len(names) > 4 else ""))
        size = (self.hi - self.lo) if self.triangles else np.zeros(3)
        length = self.context.scene.unit_settings.scale_length
        return {
            "objects": len(self.world), "triangles": self.triangles, "materials": len(self.materials),
            "size": float(size.max()) * length if np.isfinite(size).all() else 0.0, "warnings": warnings,
        }


def import_3ds(context, path, settings):
    return Importer(context, path, settings).run()
