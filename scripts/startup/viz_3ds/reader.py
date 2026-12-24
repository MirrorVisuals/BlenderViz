# SPDX-FileCopyrightText: 2026 Mirror Visuals
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Read the chunks of a .3ds file into plain Python and numpy data. No Blender data here.

A chunk is a 16-bit ID and a 32-bit length (that includes these six bytes), then its own data,
then its sub-chunks. Readers skip the IDs they do not know.
"""

from __future__ import annotations

import struct

import numpy as np

MAPS = {
    0xA200: "diffuse", 0xA33A: "diffuse2", 0xA204: "specular", 0xA210: "opacity", 0xA230: "bump",
    0xA220: "reflection", 0xA33C: "shininess", 0xA33D: "emission",
}


class Material:
    def __init__(self):
        self.name = ""
        self.diffuse = (0.8, 0.8, 0.8)  # Display (sRGB) values.
        self.specular = (0.0, 0.0, 0.0)
        self.shininess = None
        self.shin_strength = None
        self.transparency = 0.0
        self.self_illum = 0.0
        self.two_sided = False
        self.maps = {}


class TexMap:
    def __init__(self):
        self.file = ""
        self.amount = 1.0
        self.tiling = 0
        self.scale = [1.0, 1.0]
        self.offset = [0.0, 0.0]
        self.angle = 0.0


class Object:
    def __init__(self, name):
        self.name = name
        self.kind = None  # 'MESH', 'LIGHT', 'CAMERA'
        self.hidden = False
        # Mesh.
        self.verts = np.zeros((0, 3), np.float32)
        self.uvs = None
        self.faces = np.zeros((0, 3), np.int32)
        self.smooth = None
        self.groups = []  # (material name, face indices)
        self.matrix = None  # 4 rows of 3: X, Y and Z axes, origin.
        # Light and camera.
        self.location = (0.0, 0.0, 0.0)
        self.target = None
        self.color = (1.0, 1.0, 1.0)
        self.multiplier = 1.0
        self.off = False
        self.hotspot = self.falloff = 0.0
        self.roll = 0.0
        self.lens = 0.0


class Node:
    def __init__(self, tag):
        self.tag = tag
        self.id = None
        self.name = ""
        self.instance = ""
        self.parent = 0xFFFF
        self.pivot = (0.0, 0.0, 0.0)
        self.pos = (0.0, 0.0, 0.0)
        self.rot = (0.0, 0.0, 0.0, 0.0)  # Angle, axis.
        self.scale = (1.0, 1.0, 1.0)
        self.animated = False


class Scene:
    def __init__(self):
        self.materials = []
        self.objects = []
        self.nodes = []
        self.warnings = []


class Reader:
    def __init__(self, data: bytes):
        self.d = data
        self.scene = Scene()

    # -- Basics.

    def chunks(self, p, end):
        while p + 6 <= end:
            cid, size = struct.unpack_from("<HI", self.d, p)
            if size < 6:
                self.warn("The file is damaged: some data was skipped")
                return
            if p + size > end:
                self.warn("The file is cut off or damaged: some data may be missing")
            yield cid, p + 6, min(p + size, end)
            p += size

    def warn(self, text):
        if text not in self.scene.warnings:
            self.scene.warnings.append(text)

    def string(self, p, end):
        q = self.d.find(b"\0", p, end)
        q = end if q < 0 else q
        raw = self.d[p:q]
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            text = raw.decode("cp1252", "replace")
        return text, min(q + 1, end)

    def floats(self, p, end, n):
        return struct.unpack_from("<%df" % n, self.d, p) if p + 4 * n <= end else None

    def ushort(self, p, end, default=0):
        return struct.unpack_from("<H", self.d, p)[0] if p + 2 <= end else default

    def array(self, p, end, dtype, count):
        """Up to count items, fewer when the chunk is too short."""
        size = np.dtype(dtype).itemsize
        have = max(0, (end - p) // size)
        if have < count:
            self.warn("The file is cut off or damaged: some data may be missing")
            count = have
        return np.frombuffer(self.d, dtype, count, p).copy()

    def color(self, p, end, default):
        found = None
        for cid, a, b in self.chunks(p, end):
            if cid in {0x0010, 0x0013}:
                c = self.floats(a, b, 3)
            elif cid in {0x0011, 0x0012} and a + 3 <= b:
                c = tuple(x / 255.0 for x in self.d[a:a + 3])
            else:
                continue
            if c and (found is None or cid in {0x0012, 0x0013}):  # The true color, where both are there.
                found = tuple(min(max(x, 0.0), 1.0) if x == x else 0.0 for x in c)
        return found or default

    def percent(self, p, end, default):
        for cid, a, b in self.chunks(p, end):
            if cid == 0x0030 and a + 2 <= b:
                return struct.unpack_from("<h", self.d, a)[0] / 100.0
            if cid == 0x0031 and a + 4 <= b:
                return self.floats(a, b, 1)[0] / 100.0
        return default

    # -- Sections.

    def read(self):
        if len(self.d) < 6 or self.ushort(0, 6) != 0x4D4D:
            raise ValueError("not a 3DS file")
        for cid, p, end in self.chunks(0, len(self.d)):
            if cid != 0x4D4D:
                continue
            for cid, p, end in self.chunks(p, end):
                if cid == 0x3D3D:
                    self.editor(p, end)
                elif cid == 0xB000:
                    self.keyframer(p, end)
        return self.scene

    def editor(self, p, end):
        for cid, p, end in self.chunks(p, end):
            if cid == 0xAFFF:
                self.scene.materials.append(self.material(p, end))
            elif cid == 0x4000:
                ob = self.object(p, end)
                if ob.kind:
                    self.scene.objects.append(ob)

    def material(self, p, end):
        m = Material()
        for cid, p, end in self.chunks(p, end):
            if cid == 0xA000:
                m.name = self.string(p, end)[0]
            elif cid == 0xA020:
                m.diffuse = self.color(p, end, m.diffuse)
            elif cid == 0xA030:
                m.specular = self.color(p, end, m.specular)
            elif cid == 0xA040:
                m.shininess = self.percent(p, end, None)
            elif cid == 0xA041:
                m.shin_strength = self.percent(p, end, None)
            elif cid == 0xA050:
                m.transparency = self.percent(p, end, 0.0)
            elif cid == 0xA084:
                m.self_illum = self.percent(p, end, 0.0)
            elif cid == 0xA080:
                m.self_illum = m.self_illum or 1.0
            elif cid == 0xA081:
                m.two_sided = True
            elif cid in MAPS:
                t = self.texmap(p, end)
                if t.file:
                    m.maps[MAPS[cid]] = t
        return m

    def texmap(self, p, end):
        t = TexMap()
        t.amount = self.percent(p, end, 1.0)
        for cid, p, end in self.chunks(p, end):
            f = self.floats(p, end, 1)
            if cid == 0xA300:
                t.file = self.string(p, end)[0]
            elif cid == 0xA351:
                t.tiling = self.ushort(p, end)
            elif f is None:
                continue
            elif cid == 0xA354:
                t.scale[0] = f[0]
            elif cid == 0xA356:
                t.scale[1] = f[0]
            elif cid == 0xA358:
                t.offset[0] = f[0]
            elif cid == 0xA35A:
                t.offset[1] = f[0]
            elif cid == 0xA35C:
                t.angle = f[0]
        return t

    def object(self, p, end):
        name, p = self.string(p, end)
        ob = Object(name)
        for cid, p, end in self.chunks(p, end):
            if cid == 0x4100:
                ob.kind = 'MESH'
                self.mesh(ob, p, end)
            elif cid == 0x4600:
                ob.kind = 'LIGHT'
                self.light(ob, p, end)
            elif cid == 0x4700:
                f = self.floats(p, end, 8)
                if f:
                    ob.kind = 'CAMERA'
                    ob.location, ob.target, ob.roll, ob.lens = f[0:3], f[3:6], f[6], f[7]
            elif cid == 0x4010:
                ob.hidden = True
        return ob

    def mesh(self, ob, p, end):
        for cid, p, end in self.chunks(p, end):
            if cid == 0x4110:
                a = self.array(p + 2, end, "<f4", self.ushort(p, end) * 3)
                a = a[:len(a) // 3 * 3].reshape(-1, 3)
                if not np.isfinite(a).all():
                    self.warn("Some vertices have no valid position and were put at the origin")
                    a = np.nan_to_num(a, nan=0.0, posinf=0.0, neginf=0.0)
                ob.verts = a
            elif cid == 0x4140:
                a = self.array(p + 2, end, "<f4", self.ushort(p, end) * 2)
                ob.uvs = np.nan_to_num(a[:len(a) // 2 * 2].reshape(-1, 2))
            elif cid == 0x4160:
                a = self.array(p, end, "<f4", 12)
                if len(a) == 12 and np.isfinite(a).all():
                    ob.matrix = a.reshape(4, 3)
            elif cid == 0x4120:
                n = self.ushort(p, end)
                a = self.array(p + 2, end, "<u2", n * 4)
                a = a[:len(a) // 4 * 4].reshape(-1, 4)
                ob.faces = a[:, :3].astype(np.int32)
                for cid, q, qe in self.chunks(p + 2 + n * 8, end):
                    if cid == 0x4130:
                        name, q = self.string(q, qe)
                        ob.groups.append((name, self.array(q + 2, qe, "<u2", self.ushort(q, qe)).astype(np.int32)))
                    elif cid == 0x4150:
                        s = self.array(q, qe, "<u4", n)
                        ob.smooth = np.zeros(len(ob.faces), np.uint32)
                        k = min(len(s), len(ob.faces))
                        ob.smooth[:k] = s[:k]

    def light(self, ob, p, end):
        f = self.floats(p, end, 3)
        if not f:
            ob.kind = None
            return
        ob.location = f
        ob.color = self.color(p + 12, end, ob.color)
        for cid, p, end in self.chunks(p + 12, end):
            if cid == 0x4610:
                f = self.floats(p, end, 5)
                if f:
                    ob.target, ob.hotspot, ob.falloff = f[0:3], f[3], f[4]
            elif cid == 0x4620:
                ob.off = True
            elif cid == 0x465B:
                f = self.floats(p, end, 1)
                ob.multiplier = f[0] if f else 1.0

    # -- Keyframer: hierarchy, pivots, instances.

    def keyframer(self, p, end):
        for cid, p, end in self.chunks(p, end):
            if not 0xB001 <= cid <= 0xB007:
                continue
            node = Node(cid)
            for cid, p, end in self.chunks(p, end):
                if cid == 0xB030:
                    node.id = self.ushort(p, end)
                elif cid == 0xB010:
                    node.name, q = self.string(p, end)
                    node.parent = self.ushort(q + 4, end, 0xFFFF)
                elif cid == 0xB011:
                    node.instance = self.string(p, end)[0]
                elif cid == 0xB013:
                    node.pivot = self.floats(p, end, 3) or node.pivot
                elif cid == 0xB020:
                    node.pos = self.first_key(node, p, end, 3) or node.pos
                elif cid == 0xB021:
                    node.rot = self.first_key(node, p, end, 4) or node.rot
                elif cid == 0xB022:
                    node.scale = self.first_key(node, p, end, 3) or node.scale
            if node.id is None:
                node.id = len(self.scene.nodes)
            self.scene.nodes.append(node)

    def first_key(self, node, p, end, n):
        """Value of a track's first key."""
        if p + 20 > end:
            return None
        keys = struct.unpack_from("<I", self.d, p + 10)[0]
        if not keys:
            return None
        node.animated = node.animated or keys > 1
        flags = self.ushort(p + 18, end)
        value = self.floats(p + 20 + 4 * bin(flags & 0x1F).count("1"), end, n)
        return value if value and all(np.isfinite(value)) else None


def read_3ds(path) -> Scene:
    with open(path, "rb") as fh:
        return Reader(fh.read()).read()
