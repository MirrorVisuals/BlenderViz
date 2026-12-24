# SPDX-FileCopyrightText: 2026 Mirror Visuals
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Write Blender objects to a .3ds file."""

import math
import os
import re
import struct
import tempfile

import bpy
import numpy as np
from mathutils import Matrix, Vector

from . import writer as w
from .common import DUMMY, NO_PARENT, aim, rigid, rotation_to_track, to_srgb, unit_scale, western
from .importer import LIGHT_WATTS

LIMIT = 65535  # Vertices and faces of one object: their numbers are 16-bit.
MESH_TYPES = {'MESH', 'CURVE', 'SURFACE', 'FONT', 'META'}
OLD_IMAGES = {".jpg", ".tga", ".bmp", ".png", ".tif", ".gif"}


class Settings:
    def __init__(self, units='METERS', scene_units=True, selected=False, modifiers=True, hierarchy=True,
                 cameras=True, lights=True, textures=True, short_names=True):
        self.units = units
        self.scene_units = scene_units
        self.selected = selected
        self.modifiers = modifiers
        self.hierarchy = hierarchy
        self.cameras = cameras
        self.lights = lights
        self.textures = textures
        self.short_names = short_names


class Names:
    """Unique names of a limited length, not told apart by case."""

    def __init__(self, limit):
        self.limit = limit
        self.used = set()
        self.last = {}  # The number each cut name got to, so thousands of copies stay quick.

    def make(self, name, limit=None):
        limit = limit or self.limit
        name = western(name).strip() or "_"
        out = name[:limit].strip()
        start = out.lower()
        i = self.last.get(start, 0)
        while out.lower() in self.used:
            i += 1
            tail = str(i)
            out = name[:limit - len(tail)] + tail
        self.used.add(out.lower())
        self.last[start] = i
        return out


class Part:
    """One exported object, in the file's units."""

    def __init__(self, name, matrix, key=None, parent=None):
        self.name = name
        self.matrix = matrix  # Rigid.
        self.key = key  # The original object, None for an instance.
        self.parent = parent
        self.id = None


def corner_mesh(me):
    """Triangles of a mesh as arrays, with the vertices split along UV seams."""
    me.calc_loop_triangles()
    n = len(me.loop_triangles)
    if not n:
        return None
    co = np.empty(len(me.vertices) * 3, np.float32)
    me.vertices.foreach_get("co", co)
    loops = np.empty(n * 3, np.int32)
    me.loop_triangles.foreach_get("loops", loops)
    poly = np.empty(n, np.int32)
    me.loop_triangles.foreach_get("polygon_index", poly)
    corner_vert = np.empty(len(me.loops), np.int32)
    me.loops.foreach_get("vertex_index", corner_vert)
    vert = corner_vert[loops]
    count = len(me.polygons)
    start, total = np.empty(count, np.int32), np.empty(count, np.int32)
    me.polygons.foreach_get("loop_start", start)
    me.polygons.foreach_get("loop_total", total)
    material = np.empty(count, np.int32)
    me.polygons.foreach_get("material_index", material)
    smooth = np.empty(count, bool)
    me.polygons.foreach_get("use_smooth", smooth)
    if smooth.any():
        groups = np.array(me.calc_smooth_groups(use_bitflags=True)[0], dtype=np.int64).astype(np.uint32)
        groups[~smooth] = 0
    else:
        groups = np.zeros(count, np.uint32)

    # Edges inside a face (from splitting it into triangles) are marked as not visible.
    tri = loops.reshape(-1, 3)
    after = np.where(tri + 1 == (start + total)[poly][:, None], start[poly][:, None], tri + 1)
    before = np.where(tri == start[poly][:, None], (start + total)[poly][:, None] - 1, tri - 1)
    nxt = np.roll(tri, -1, axis=1)
    flags = (((nxt == after) | (nxt == before)) * np.array([4, 2, 1])).sum(1).astype(np.uint16)

    layer = next((uv for uv in me.uv_layers if uv.active_render), None)
    uv = None
    if layer is not None:
        uv = np.empty(len(me.loops) * 2, np.float32)
        layer.uv.foreach_get("vector", uv)
        uv = np.nan_to_num(uv.reshape(-1, 2)[loops]) + 0.0
        # Compare bits, which is quicker than unique rows of floats.
        packed = np.ascontiguousarray(uv).view(np.uint64).reshape(-1)
        order = np.lexsort((packed, vert))
        sv, sp = vert[order], packed[order]
        new = np.concatenate(([True], (sv[1:] != sv[:-1]) | (sp[1:] != sp[:-1])))
        ids = np.empty(len(order), np.int64)
        ids[order] = np.cumsum(new) - 1
        keep = order[new]
        return {"co": co.reshape(-1, 3)[vert[keep]], "uv": uv[keep], "tri": ids.reshape(-1, 3),
                "flags": flags, "groups": groups[poly], "material": material[poly]}
    used, inverse = np.unique(vert, return_inverse=True)
    return {"co": co.reshape(-1, 3)[used], "uv": None, "tri": inverse.reshape(-1, 3),
            "flags": flags, "groups": groups[poly], "material": material[poly]}


def split_faces(tri):
    """Runs of faces that fit in one object."""
    out, a = [], 0
    while a < len(tri):
        b = min(a + LIMIT, len(tri))
        while b - a > LIMIT // 3:
            count = len(np.unique(tri[a:b]))
            if count <= LIMIT:
                break
            b = a + max(int((b - a) * LIMIT / count * 0.99), LIMIT // 3)
        out.append((a, b))
        a = b
    return out


def socket_by_id(sockets, identifier):
    return next((s for s in sockets if s.identifier == identifier), None)


def source(socket, path=()):
    """Where a socket's value comes from, through reroutes, muted links and node groups.

    ``path`` holds the group nodes the socket is inside of. Returns the node (None when nothing
    is connected), its output socket or else the unconnected input, and the path there.
    """
    for _ in range(200):
        link = next((k for k in socket.links if not k.is_muted), None)
        if link is None:
            return None, socket, path
        node, out = link.from_node, link.from_socket
        if node.type == 'REROUTE':
            after = node.inputs[0]
        elif node.type == 'GROUP' and node.node_tree:
            inner = next((n for n in node.node_tree.nodes if n.type == 'GROUP_OUTPUT' and n.is_active_output), None)
            after = socket_by_id(inner.inputs, out.identifier) if inner else None
            path += (node,)
        elif node.type == 'GROUP_INPUT' and path:
            after = socket_by_id(path[-1].inputs, out.identifier)
            path = path[:-1]
        else:
            return node, out, path
        if after is None:
            break
        socket = after
    return None, socket, path


def value(socket, path=()):
    """Value of an input, from group inputs and Color and Value nodes too."""
    node, end, _ = source(socket, path)
    if node is not None and node.type not in {'RGB', 'VALUE'}:
        return socket.default_value
    v = end.default_value
    if hasattr(socket.default_value, "__len__") != hasattr(v, "__len__"):  # A color into a value, or the reverse.
        return sum(v[:3]) / 3 if hasattr(v, "__len__") else (v,) * len(socket.default_value)
    return v


def textures(socket, path=(), seen=None):
    """The image textures behind a socket: (node, name of the output used, path)."""
    seen = set() if seen is None else seen
    node, out, path = source(socket, path)
    if node is None or (node, path) in seen:
        return []
    seen.add((node, path))
    if node.type == 'TEX_IMAGE':
        return [(node, out.name, path)] if node.image and not node.mute else []
    found = []
    for s in node.inputs:
        if s.is_linked:
            found += textures(s, path, seen)
    return found


def shaders(socket, path=(), seen=None):
    """The shaders behind a socket: (node, path, socket of a transparency mask or None, its path)."""
    seen = set() if seen is None else seen
    node, _, path = source(socket, path)
    if node is None or (node, path) in seen:
        return []
    seen.add((node, path))
    if node.type not in {'MIX_SHADER', 'ADD_SHADER'}:
        return [(node, path, None, ())]
    first, second = [s for s in node.inputs if s.type == 'SHADER']
    found = shaders(second, path, seen)
    if node.type == 'MIX_SHADER':
        clear = source(first, path)[0]
        if clear is not None and clear.type == 'BSDF_TRANSPARENT':  # Leaves and other cut-outs.
            found = [(n, p, m or node.inputs[0], q if m else path) for n, p, m, q in found]
    return found + shaders(first, path, seen)


# Which shader of a mix says most about the look.
SHADERS = ('BSDF_PRINCIPLED', 'BSDF_DIFFUSE', 'SUBSURFACE_SCATTERING', 'BSDF_TRANSLUCENT', 'BSDF_GLASS',
           'BSDF_REFRACTION', 'BSDF_GLOSSY', 'BSDF_METALLIC', 'BSDF_SHEEN', 'EMISSION', 'BSDF_TRANSPARENT')


class Exporter:
    def __init__(self, context, path, settings):
        self.context = context
        self.path = path
        self.s = settings
        length = context.scene.unit_settings.scale_length if settings.scene_units else 1.0
        self.k = 1.0 / unit_scale(settings.units, length)
        self.names = Names(10 if settings.short_names else 60)
        self.mat_names = Names(16 if settings.short_names else 60)
        self.file_names = Names(12)
        self.materials = {}  # Material -> name in the file.
        self.material_chunks = []
        self.images = {}
        self.objects = []
        self.parts = []
        self.frame_nodes = []  # Cameras and lights: functions of a node ID.
        self.cache = {}
        self.triangles = 0
        self.size = 0
        self.split = 0
        self.warnings = []
        self.skipped = {}

    def scaled(self, m):
        m = rigid(m)
        m.translation *= self.k
        return m

    # -- Materials.

    def image_file(self, img):
        """Name of an image in the file. Copies it next to the model, unless that is off."""
        if img in self.images:
            return self.images[img]
        source = bpy.path.abspath(img.filepath, library=img.library) if img.filepath else ""
        base = bpy.path.basename(source) or bpy.path.clean_name(img.name) + ".png"
        if not self.s.textures:
            self.images[img] = base
            return base
        stem, ext = os.path.splitext(base)
        ext = {".jpeg": ".jpg", ".tiff": ".tif"}.get(ext.lower(), ext.lower())
        plain = img.source == 'FILE' and ext in OLD_IMAGES and not img.is_dirty
        ext = ext if plain else ".png"
        if self.s.short_names:
            stem = re.sub(r"[^A-Za-z0-9_-]", "", stem) or "map"
        limit = 8 if self.s.short_names else 60
        folder = os.path.dirname(os.path.abspath(self.path))
        data = None
        try:
            if plain:
                if img.packed_file:
                    data = img.packed_file.data
                elif os.path.isfile(source):
                    with open(source, "rb") as fh:
                        data = fh.read()
            elif len(img.pixels):
                data = self.png(img)
        except (OSError, RuntimeError) as ex:
            self.warnings.append("Texture %s could not be read (%s)" % (base, ex))
        if data is None:
            self.warnings.append("Texture not found: " + base)
            name = self.file_names.make(stem, limit) + ext
        else:
            while True:
                name = self.file_names.make(stem, limit) + ext
                target = os.path.join(folder, name)
                if not os.path.exists(target):
                    try:
                        with open(target, "wb") as fh:
                            fh.write(data)
                    except OSError as ex:
                        self.warnings.append("Texture %s could not be copied (%s)" % (base, ex))
                    break
                # Never write over another file: only use one that is the same picture.
                if os.path.isfile(target) and os.path.getsize(target) == len(data):
                    with open(target, "rb") as fh:
                        if fh.read() == data:
                            break
        self.images[img] = name
        return name

    @staticmethod
    def png(img):
        """The image as the bytes of a PNG file."""
        with tempfile.TemporaryDirectory() as folder:
            target = os.path.join(folder, "image.png")
            copy = img.copy()
            try:
                if img.is_dirty or img.source == 'GENERATED':
                    copy.pixels.foreach_set(np.array(img.pixels[:], np.float32))
                copy.file_format = 'PNG'
                copy.save(filepath=target)
            finally:
                bpy.data.images.remove(copy)
            with open(target, "rb") as fh:
                return fh.read()

    def map_chunk(self, cid, found, amount=1.0):
        node, output, path = found
        flags = {'CLIP': 0x10, 'MIRROR': 0x02}.get(node.extension, 0)
        if cid == 0xA210 and output == "Alpha":
            flags |= 0x40
        parts = [w.chunk(0x0030, struct.pack("<h", round(amount * 100))),
                 w.chunk(0xA300, w.text(self.image_file(node.image))), w.chunk(0xA351, w.ushort(flags))]
        mapping, _, path = source(node.inputs["Vector"], path)
        if mapping is not None and mapping.type == 'MAPPING' and mapping.vector_type == 'POINT':
            m = mapping.inputs
            loc, rot, scale = value(m["Location"], path), value(m["Rotation"], path), value(m["Scale"], path)
            parts += [w.chunk(0xA354, w.floats(scale[0])), w.chunk(0xA356, w.floats(scale[1])),
                      w.chunk(0xA358, w.floats(loc[0])), w.chunk(0xA35A, w.floats(loc[1])),
                      w.chunk(0xA35C, w.floats(math.degrees(rot[2])))]
        return w.chunk(cid, *parts)

    def material(self, mat):
        if mat in self.materials:
            return self.materials[mat]
        name = self.materials[mat] = self.mat_names.make(mat.name)
        color, alpha, rough, glow = mat.diffuse_color[:3], mat.diffuse_color[3], mat.roughness, 0.0
        maps = []
        out = mat.node_tree.get_output_node('ALL') if mat.node_tree else None
        found = [f for f in shaders(out.inputs["Surface"]) if f[0].type in SHADERS] if out else []
        if found:
            def rank(f):
                base = f[0].inputs.get("Base Color") or f[0].inputs["Color"]
                return SHADERS.index(f[0].type), not textures(base, f[1])

            node, path, mask, mask_path = min(found, key=rank)
            i = node.inputs
            base = i.get("Base Color") or i["Color"]
            color = value(base, path)[:3]
            rough = value(i["Roughness"], path) if "Roughness" in i else 0.5
            alpha = {'BSDF_TRANSPARENT': 0.0, 'BSDF_GLASS': 0.1, 'BSDF_REFRACTION': 0.1}.get(node.type, 1.0)
            if node.type == 'EMISSION':
                glow = min(value(i["Strength"], path), 1.0)
            elif node.type == 'BSDF_PRINCIPLED':
                if max(value(i["Emission Color"], path)[:3]) > 0:
                    glow = min(value(i["Emission Strength"], path), 1.0)
                # The format has no refraction: clear glass becomes 90% see-through.
                alpha = min(value(i["Alpha"], path), 1.0 - 0.9 * value(i["Transmission Weight"], path))
            pictures = textures(base, path)
            if pictures:
                # Of several, such as a color with a mask, the one that is a color.
                picture = next((p for p in pictures if not p[0].image.colorspace_settings.is_data), pictures[0])
                mix, _, mix_path = source(base, path)
                amount = 1.0
                color = (0.8, 0.8, 0.8)
                if mix.type == 'MIX' and mix.data_type == 'RGBA' and mix.blend_type == 'MIX' and \
                        source(mix.inputs["Factor"], mix_path)[0] is None and source(mix.inputs[6], mix_path)[0] is None:
                    amount = value(mix.inputs["Factor"], mix_path)
                    color = value(mix.inputs[6], mix_path)[:3]
                maps.append(self.map_chunk(0xA200, picture, amount))
            pictures = textures(i["Alpha"], path) if "Alpha" in i else []
            if not pictures and mask is not None:
                pictures = textures(mask, mask_path)
            if pictures:
                maps.append(self.map_chunk(0xA210, pictures[0]))
                alpha = 1.0
            if "Normal" in i:
                bump, _, bump_path = source(i["Normal"], path)
                if bump is not None and bump.type == 'BUMP':
                    pictures = textures(bump.inputs["Height"], bump_path)
                    if pictures:
                        maps.append(self.map_chunk(0xA230, pictures[0], value(bump.inputs["Strength"], bump_path)))
        shown = to_srgb(color)
        shine = min(max(1.0 - rough, 0.0), 1.0)
        parts = [w.chunk(0xA000, w.text(name)), w.color(0xA010, shown), w.color(0xA020, shown),
                 w.color(0xA030, (0.9, 0.9, 0.9)), w.percent(0xA040, shine), w.percent(0xA041, shine * 0.5),
                 w.percent(0xA050, 1.0 - min(max(alpha, 0.0), 1.0)), w.percent(0xA052, 0.0), w.percent(0xA053, 0.0),
                 w.chunk(0xA100, w.ushort(3)), w.percent(0xA084, max(glow, 0.0))]
        if not mat.use_backface_culling:
            parts.append(w.chunk(0xA081))
        self.material_chunks.append(w.chunk(0xAFFF, *parts, *maps))
        return name

    # -- Objects.

    def add_mesh(self, ob, original, matrix, is_instance):
        data = getattr(ob, "data", None)
        key = data.as_pointer() if ob.type == 'MESH' and data and is_instance else None
        geo = self.cache.get(key) if key else None
        if geo is None:
            source = original if not self.s.modifiers and not is_instance else ob
            me = source.to_mesh()
            if me is None:
                return
            try:
                geo = corner_mesh(me) or {}
            finally:
                source.to_mesh_clear()
            if key:
                self.cache[key] = geo
        if not geo:
            return
        slots = [s.material.original if s.material else None for s in ob.material_slots]
        a = np.array(matrix, dtype=np.float64)
        co = ((geo["co"] @ a[:3, :3].T + a[:3, 3]) * self.k).astype("<f4")
        if not np.isfinite(co).all():
            self.warnings.append("%s has invalid positions and was left out" % original.name)
            return
        tri, flags = geo["tri"], geo["flags"]
        if matrix.determinant() < 0:  # Mirrored: turn the faces round.
            tri = tri[:, ::-1]
            flags = ((flags & 4) >> 1) | ((flags & 2) << 1) | (flags & 1)
        slot = np.clip(geo["material"], 0, max(len(slots) - 1, 0))
        place = self.scaled(matrix)
        runs = split_faces(tri)
        self.split += len(runs) > 1
        for number, (begin, end) in enumerate(runs):
            used, local = np.unique(tri[begin:end], return_inverse=True)
            local = local.reshape(-1, 3)
            n = end - begin
            faces = np.empty((n, 4), "<u2")
            faces[:, :3] = local
            faces[:, 3] = flags[begin:end]
            subs = []
            for i, mat in enumerate(slots):
                if mat is None:
                    continue
                index = np.flatnonzero(slot[begin:end] == i)
                if len(index):
                    subs.append(w.chunk(0x4130, w.text(self.material(mat)), w.ushort(len(index)),
                                        index.astype("<u2").tobytes()))
            subs.append(w.chunk(0x4150, geo["groups"][begin:end].astype("<u4").tobytes()))
            parts = [w.chunk(0x4110, w.ushort(len(used)), co[used].tobytes())]
            if geo["uv"] is not None:
                parts.append(w.chunk(0x4140, w.ushort(len(used)), geo["uv"][used].astype("<f4").tobytes()))
            axes = place.to_3x3().transposed()
            parts.append(w.chunk(0x4160, w.floats(*axes[0], *axes[1], *axes[2], *place.translation)))
            parts.append(w.chunk(0x4120, w.ushort(n), faces.tobytes(), *subs))
            name = self.names.make(original.name)
            self.objects.append(w.chunk(0x4000, w.text(name), w.chunk(0x4100, *parts)))
            self.size += len(self.objects[-1])
            if self.size > w.MAX_SIZE:
                raise w.TooLarge
            self.parts.append(Part(name, place, None if is_instance or number else original,
                                   None if is_instance else original.parent))
            self.triangles += n

    def add_camera(self, ob, matrix):
        m = self.scaled(matrix)
        loc = m.translation.copy()
        target = loc + m.to_3x3() @ Vector((0.0, 0.0, -10.0 * self.k))
        turn = aim(loc, target, 0.0).to_3x3().inverted() @ m.to_3x3()
        roll = -math.degrees(math.atan2(turn[1][0], turn[0][0]))
        cam = ob.data
        if cam.type != 'PERSP':
            self.warnings.append("%s: the format only has perspective cameras" % ob.name)
        fov = math.degrees(cam.angle_x)
        name = self.names.make(ob.name)
        self.objects.append(w.chunk(0x4000, w.text(name), w.chunk(0x4700, w.floats(*loc, *target, roll, 2400.0 / fov))))
        self.frame_nodes.append((0xB003, name, [w.track(0xB020, *loc), w.track(0xB023, fov), w.track(0xB024, roll)]))
        self.frame_nodes.append((0xB004, name, [w.track(0xB020, *target)]))

    def add_light(self, ob, matrix):
        light = ob.data
        if light.type == 'SUN':
            self.skip("sun lights")
            return
        m = self.scaled(matrix)
        loc = m.translation.copy()
        color = to_srgb(light.color)
        name = self.names.make(ob.name)
        parts = [w.floats(*loc), w.chunk(0x0010, w.floats(*color)), w.chunk(0x465B, w.floats(light.energy / LIGHT_WATTS))]
        tracks = [w.track(0xB020, *loc), w.track(0xB025, *color)]
        if light.type == 'SPOT':
            target = loc + m.to_3x3() @ Vector((0.0, 0.0, -10.0 * self.k))
            falloff = math.degrees(light.spot_size)
            hotspot = falloff * (1.0 - light.spot_blend)
            parts.append(w.chunk(0x4610, w.floats(*target, hotspot, falloff)))
            tracks += [w.track(0xB027, hotspot), w.track(0xB028, falloff), w.track(0xB024, 0.0)]
            self.frame_nodes.append((0xB007, name, tracks))
            self.frame_nodes.append((0xB006, name, [w.track(0xB020, *target)]))
        else:
            self.frame_nodes.append((0xB005, name, tracks))
        self.objects.append(w.chunk(0x4000, w.text(name), w.chunk(0x4600, *parts)))

    def skip(self, what):
        self.skipped[what] = self.skipped.get(what, 0) + 1

    def hierarchy(self):
        """Nodes with their parents. Empties that hold exported objects become dummies."""
        by_key = {p.key: p for p in self.parts if p.key is not None}
        for part in list(self.parts):
            up = part.parent
            while up is not None:
                if up not in by_key and up.type == 'EMPTY':
                    dummy = Part(self.names.make(up.name), self.scaled(up.matrix_world), up, up.parent)
                    by_key[up] = dummy
                    self.parts.append(dummy)
                up = up.parent
        for part in self.parts:
            up = part.parent
            while up is not None and up not in by_key:
                up = up.parent
            part.parent = by_key.get(up)

        ordered = []
        for part in self.parts:  # Parents first.
            chain = []
            while part is not None and part.id is None and part not in chain:
                chain.append(part)
                part = part.parent
            for p in reversed(chain):
                p.id = len(ordered)
                ordered.append(p)
        nodes = []
        for p in ordered:
            local = p.parent.matrix.inverted() @ p.matrix if p.parent else p.matrix
            loc, rot, _ = local.decompose()
            dummy = p.key is not None and p.key.type == 'EMPTY'
            extra = [w.chunk(0xB011, w.text(p.name))] if dummy else []
            nodes.append(w.node(0xB002, p.id, DUMMY if dummy else p.name, p.parent.id if p.parent else NO_PARENT,
                                *extra, w.chunk(0xB013, w.floats(0.0, 0.0, 0.0)), w.track(0xB020, *loc),
                                w.track(0xB021, *rotation_to_track(rot)), w.track(0xB022, 1.0, 1.0, 1.0)))
        for tag, name, tracks in self.frame_nodes:
            nodes.append(w.node(tag, len(nodes), name, NO_PARENT, *tracks))
        if len(nodes) >= NO_PARENT:
            self.warnings.append("Too many objects for a hierarchy: it was left out")
            return b""
        return w.keyframer(nodes)

    def run(self):
        depsgraph = self.context.evaluated_depsgraph_get()
        for inst in depsgraph.object_instances:
            ob = inst.object
            original = ob.original
            owner = inst.parent.original if inst.is_instance and inst.parent else original
            if self.s.selected and not owner.select_get():
                continue
            if not inst.show_self:
                continue
            matrix = Matrix(inst.matrix_world)
            if ob.type in MESH_TYPES:
                self.add_mesh(ob, original, matrix, inst.is_instance)
            elif ob.type == 'CAMERA' and self.s.cameras:
                self.add_camera(ob, matrix)
            elif ob.type == 'LIGHT' and self.s.lights:
                self.add_light(ob, matrix)
            elif ob.type not in {'EMPTY', 'CAMERA', 'LIGHT'}:
                self.skip(ob.type.lower().replace("_", " ") + " objects")
        if not self.objects:
            raise ValueError("nothing to export")
        frames = self.hierarchy() if self.s.hierarchy else b""
        data = w.document(self.material_chunks, self.objects, frames)
        # An existing file is only replaced once the new one is complete.
        part = self.path + ".part"
        try:
            with open(part, "wb") as fh:
                fh.write(data)
            os.replace(part, self.path)
        finally:
            if os.path.exists(part):
                os.remove(part)
        if self.split:
            self.warnings.append("%d large objects were split, as an object holds up to 65535 triangles" % self.split)
        if self.skipped:
            self.warnings.append("Not in the file: " + ", ".join("%d %s" % (n, k) for k, n in self.skipped.items()))
        return {"objects": len(self.objects), "triangles": self.triangles, "materials": len(self.materials),
                "warnings": self.warnings}


def export_3ds(context, path, settings):
    return Exporter(context, path, settings).run()
